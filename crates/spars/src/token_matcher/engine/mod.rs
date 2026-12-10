use super::start_index::StartIndex;
use super::{CompiledPattern, PatternItemIndex, Quantifier, TokenMatch};
use crate::dependency_matcher::predicates::{validate_constraints, Needs, TokenValues};
use crate::{Doc, Lexicon, Result, TokenIndex};
use std::collections::HashSet;

#[derive(Clone, Copy, Eq, PartialEq, Hash)]
struct State {
    pattern: usize,
    node: usize,
    start: usize,
}

/// Which patterns receive a new state at each token.
#[derive(Clone, Copy)]
pub(super) enum Starts<'a> {
    /// Only patterns whose first node can match the token, from the matcher's index.
    Indexed(&'a StartIndex),
    /// Every pattern with nodes, as spaCy does; the reference for the indexed path.
    #[cfg(test)]
    All,
}

pub(super) fn find(
    patterns: &[CompiledPattern],
    starts: Starts<'_>,
    doc: &Doc,
    lexicon: Option<&Lexicon>,
    alignments: bool,
) -> Result<Vec<TokenMatch>> {
    if patterns.iter().all(|pattern| pattern.nodes.is_empty()) {
        return Ok(Vec::new());
    }
    let constraints = patterns
        .iter()
        .flat_map(|p| &p.items)
        .flat_map(|item| &item.constraints);
    let mut needs = Needs {
        lower: validate_constraints(constraints, doc)?,
        ..Needs::default()
    };
    for item in patterns.iter().flat_map(|pattern| &pattern.items) {
        needs.add(&item.lexical);
    }
    let values = TokenValues::new(doc, needs, lexicon)?;
    // For short patterns the extra lookup costs more than repeated suffix work.
    // Separate compiled paths keep ordinary matching free of per-state overhead.
    match (patterns.iter().any(needs_suffix_cache), alignments) {
        (true, false) => run::<true, NoPaths>(patterns, starts, doc, &values),
        (false, false) => run::<false, NoPaths>(patterns, starts, doc, &values),
        (true, true) => run::<true, PathArena>(patterns, starts, doc, &values),
        (false, true) => run::<false, PathArena>(patterns, starts, doc, &values),
    }
}

/// The record a search path keeps of the tokens it consumed, from which a match's alignments
/// are read. spaCy records `(item, length)` at every node a path visits and reports, for each
/// length, the largest item recorded at it (`matcher.pyx`, `Matcher.__call__`). Items never
/// decrease along a path, so that is the item of the node that consumed the token, which is
/// what [`Paths::consume`] records.
trait Paths: Default {
    /// A path's position in the record; copied with its search state.
    type Path: Copy;
    /// The path of a state that has consumed no token.
    fn root(&self) -> Self::Path;
    /// `path` followed by one token consumed by pattern item `item`.
    fn consume(&mut self, path: Self::Path, item: usize) -> Self::Path;
    /// The items of the first `length` tokens of `path`, or `None` when nothing is recorded.
    fn alignments(&self, path: Self::Path, length: usize) -> Option<Vec<PatternItemIndex>>;
    /// Frees what no path in `live` can reach and rewrites `live` to match. Called between
    /// tokens, when the carried states hold every path that can still emit a match.
    fn reclaim(&mut self, live: &mut [(State, Self::Path)]);
}

/// Records nothing; the search without alignments.
#[derive(Default)]
struct NoPaths;
impl Paths for NoPaths {
    type Path = ();
    fn root(&self) {}
    fn consume(&mut self, _path: (), _item: usize) {}
    fn alignments(&self, _path: (), _length: usize) -> Option<Vec<PatternItemIndex>> {
        None
    }
    fn reclaim(&mut self, _live: &mut [(State, ())]) {}
}

/// Every path's consumed tokens as runs: consecutive tokens matched by the same pattern item.
/// A path carries its open run and links to its closed runs, which branches share. Items never
/// decrease along a path, so a path closes at most one run per pattern item, and a `*` item
/// matching many tokens costs one run rather than one record per token.
#[derive(Default)]
struct PathArena {
    runs: Vec<Run>,
    /// `runs` length at which [`Paths::reclaim`] next compacts.
    next_reclaim: usize,
    /// Per run during a reclaim pass: [`NO_RUN`] when unreachable, otherwise its new index.
    remap: Vec<usize>,
}

/// Marks a path with no closed run.
const NO_RUN: usize = usize::MAX;

/// The fewest runs worth a reclaim pass. Unit tests lower it to 1, so the randomized
/// comparisons free and move runs even on short documents; each pass still waits for the
/// growth set in [`Paths::reclaim`] before the next.
const MIN_RECLAIM: usize = if cfg!(test) { 1 } else { 4096 };

#[derive(Clone, Copy)]
struct Run {
    item: usize,
    /// Tokens in the run; at least 1.
    count: usize,
    /// The run before this one on the path: an earlier index, or [`NO_RUN`].
    previous: usize,
}

#[derive(Clone, Copy)]
struct RunPath {
    /// The path's last closed run, or [`NO_RUN`].
    closed: usize,
    /// The open run's item; meaningless while `count` is 0.
    item: usize,
    /// Tokens in the open run; 0 before the path's first token.
    count: usize,
}

impl Paths for PathArena {
    type Path = RunPath;
    fn root(&self) -> RunPath {
        RunPath {
            closed: NO_RUN,
            item: 0,
            count: 0,
        }
    }
    fn consume(&mut self, path: RunPath, item: usize) -> RunPath {
        if path.count > 0 && path.item == item {
            return RunPath {
                count: path.count + 1,
                ..path
            };
        }
        let closed = if path.count == 0 {
            path.closed
        } else {
            self.runs.push(Run {
                item: path.item,
                count: path.count,
                previous: path.closed,
            });
            self.runs.len() - 1
        };
        RunPath {
            closed,
            item,
            count: 1,
        }
    }
    fn alignments(&self, path: RunPath, length: usize) -> Option<Vec<PatternItemIndex>> {
        let mut items = vec![PatternItemIndex(0); length];
        let mut end = length;
        let (mut item, mut count, mut previous) = (path.item, path.count, path.closed);
        loop {
            // A match covers exactly the tokens its path consumed.
            debug_assert!(count <= end);
            items[end - count..end].fill(PatternItemIndex(item));
            end -= count;
            if previous == NO_RUN {
                break;
            }
            Run {
                item,
                count,
                previous,
            } = self.runs[previous];
        }
        // Every token of the match was consumed by the path; an unfilled entry would read as item 0.
        assert_eq!(end, 0, "an alignment path covers exactly its match");
        Some(items)
    }
    fn reclaim(&mut self, live: &mut [(State, RunPath)]) {
        if self.runs.len() < self.next_reclaim.max(MIN_RECLAIM) {
            return;
        }
        // Mark the runs each live path reaches, stopping where another path already marked.
        self.remap.clear();
        self.remap.resize(self.runs.len(), NO_RUN);
        for (_, path) in live.iter() {
            let mut run = path.closed;
            while run != NO_RUN && self.remap[run] == NO_RUN {
                self.remap[run] = 0;
                run = self.runs[run].previous;
            }
        }
        // Keep marked runs in order. `previous` is an earlier index, so it is already remapped.
        let mut kept = 0;
        for index in 0..self.runs.len() {
            if self.remap[index] == NO_RUN {
                continue;
            }
            let run = self.runs[index];
            let previous = match run.previous {
                NO_RUN => NO_RUN,
                previous => self.remap[previous],
            };
            self.runs[kept] = Run { previous, ..run };
            self.remap[index] = kept;
            kept += 1;
        }
        self.runs.truncate(kept);
        for (_, path) in live.iter_mut() {
            if path.closed != NO_RUN {
                path.closed = self.remap[path.closed];
            }
        }
        // A pass walks every live path and surviving run. Waiting for four times that many runs
        // keeps its cost to about 1% while thousands of `*` paths stay live (measured on
        // `[{} *, {}, absent]` over 8,000 tokens); reclaiming at twice the surviving runs alone
        // cost 10% there.
        self.next_reclaim = (kept + live.len()) * 4;
    }
}

fn needs_suffix_cache(pattern: &CompiledPattern) -> bool {
    pattern
        .nodes
        .iter()
        .filter(|node| matches!(node.quantifier, Quantifier::Optional | Quantifier::Star))
        .take(9)
        .count()
        > 8
}

#[inline(never)]
fn run<const CACHE_SUFFIXES: bool, P: Paths>(
    patterns: &[CompiledPattern],
    starts: Starts<'_>,
    doc: &Doc,
    values: &TokenValues<'_>,
) -> Result<Vec<TokenMatch>> {
    let branching: Vec<bool> = if CACHE_SUFFIXES {
        patterns.iter().map(needs_suffix_cache).collect()
    } else {
        Vec::new()
    };
    let mut visited = HashSet::new();
    let mut states = Vec::new();
    let mut retained = Vec::new();
    let mut branches = Vec::new();
    let mut unique_states = HashSet::new();
    let mut seen = HashSet::new();
    let mut output = Vec::new();
    let mut cache: Vec<Vec<Option<bool>>> =
        patterns.iter().map(|p| vec![None; p.items.len()]).collect();
    // Patterns with cached item results at the current token, so the reset at the next
    // token visits only them instead of every registered pattern.
    let mut touched: Vec<usize> = Vec::new();
    let mut dirty = vec![false; patterns.len()];
    let mut candidates = Vec::new();
    let mut paths = P::default();
    // A match found by several paths keeps the alignments of the first, as in spaCy.
    let mut emit = |paths: &P, pattern: usize, start: usize, end: usize, path: P::Path| {
        if start < end && seen.insert((patterns[pattern].name.as_str(), start, end)) {
            output.push(TokenMatch {
                rule: patterns[pattern].name.clone(),
                start: TokenIndex(start),
                end: TokenIndex(end),
                alignments: paths.alignments(path, end - start),
            });
        }
    };
    for index in 0..doc.tokens().len() {
        visited.clear();
        for pattern in touched.drain(..) {
            cache[pattern].fill(None);
            dirty[pattern] = false;
        }
        let token = doc.token(TokenIndex(index))?;
        // New states follow the states carried from earlier tokens, in pattern order.
        match starts {
            Starts::Indexed(start_index) => start_index.candidates(token, values, &mut candidates),
            #[cfg(test)]
            Starts::All => {
                // The reference also clears every pattern's cache, as before indexing.
                for values in &mut cache {
                    values.fill(None);
                }
                candidates.clear();
                candidates.extend(
                    (0..patterns.len()).filter(|&pattern| !patterns[pattern].nodes.is_empty()),
                );
            }
        }
        let root = paths.root();
        states.extend(candidates.iter().map(|&pattern| {
            let state = State {
                pattern,
                node: 0,
                start: index,
            };
            (state, root)
        }));
        for (mut state, path) in states.drain(..) {
            let pattern = &patterns[state.pattern];
            loop {
                // Reaching the same state at this token repeats the same emissions
                // and branches. Keep its first traversal, including optional skips.
                if CACHE_SUFFIXES && branching[state.pattern] && !visited.insert(state) {
                    break;
                }
                let node = &pattern.nodes[state.node];
                let matches = if let Some(value) = cache[state.pattern][node.item] {
                    value
                } else {
                    let item = &pattern.items[node.item];
                    let mut value =
                        item.lexical
                            .matches(values, index, &pattern.lengths, node.item)?;
                    if value {
                        for constraint in &item.constraints {
                            if !constraint.matches(token, values)? {
                                value = false;
                                break;
                            }
                        }
                    }
                    cache[state.pattern][node.item] = Some(value);
                    if !dirty[state.pattern] {
                        dirty[state.pattern] = true;
                        touched.push(state.pattern);
                    }
                    value
                };
                let final_node = state.node + 1 == pattern.nodes.len();
                match node.quantifier {
                    Quantifier::One | Quantifier::Negated => {
                        let matches = matches != matches!(node.quantifier, Quantifier::Negated);
                        if matches {
                            let consumed = paths.consume(path, node.item);
                            if final_node {
                                emit(&paths, state.pattern, state.start, index + 1, consumed);
                            } else {
                                state.node += 1;
                                retained.push((state, consumed));
                            }
                        }
                        break;
                    }
                    Quantifier::Star => {
                        if final_node {
                            emit(&paths, state.pattern, state.start, index, path);
                            if matches {
                                retained.push((state, paths.consume(path, node.item)));
                            }
                            break;
                        }
                        if matches {
                            branches.push((state, paths.consume(path, node.item)));
                        }
                        state.node += 1;
                    }
                    Quantifier::Optional => {
                        if final_node {
                            emit(&paths, state.pattern, state.start, index, path);
                            if matches {
                                let consumed = paths.consume(path, node.item);
                                emit(&paths, state.pattern, state.start, index + 1, consumed);
                            }
                            break;
                        }
                        state.node += 1;
                        if matches {
                            branches.push((state, paths.consume(path, node.item)));
                        }
                    }
                }
            }
        }
        // Equivalent states have identical future emissions. Retaining their first
        // occurrence preserves match order while avoiding combinatorial path growth.
        // The path is not part of the key: the first occurrence's path is the one spaCy reports.
        unique_states.clear();
        for (state, path) in retained.drain(..).chain(branches.drain(..)) {
            if unique_states.insert(state) {
                states.push((state, path));
            }
        }
        paths.reclaim(&mut states);
    }
    for (state, path) in states {
        if patterns[state.pattern].nodes[state.node..]
            .iter()
            .all(|node| matches!(node.quantifier, Quantifier::Star | Quantifier::Optional))
        {
            emit(&paths, state.pattern, state.start, doc.tokens().len(), path);
        }
    }
    Ok(output)
}

#[cfg(test)]
mod tests;
