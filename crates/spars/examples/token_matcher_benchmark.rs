//! Token Matcher workloads with many rules: registration, matching, and removal are timed
//! separately, and a hash of the ordered matches lets two builds be compared for identical output.
//!
//! Usage: `token_matcher_benchmark TOKENS PATTERNS MIX REPEATS [VOCABULARY [GREEDY_RULES [SEARCH]]]`.
//! Patterns and documents use words from a vocabulary of `VOCABULARY` words (default 200);
//! documents use at most the first 9,973 of them. Each pattern is registered as its own rule, and
//! the first `GREEDY_RULES` rules (default 0) are registered with `Greedy::Longest`. `MIX` is
//! `indexed` (every pattern starts with an exact `Text` or `Lower` value), `mixed` (half of the
//! patterns start with an exact value), `unindexed` (no pattern starts with an exact value) or
//! `branching` (nine optional items before a final one, which take the native search's
//! per-token suffix cache), `any-star` (`[{} *, absent word]`) or `any-star-one`
//! (`[{} *, {}, absent word]`). The last two never match but keep a search path alive from every
//! token to the end of the document, so their time grows with the square of TOKENS; they
//! measure how much an alignment search holds for paths that are still live or already dead. `SEARCH` is `plain` (the default, `find_matches`) or `alignments`
//! (`find_matches_with` with `TokenMatchOptions::alignments`).
//! Matching reports the median, minimum and maximum of `REPEATS` calls after one warmup call;
//! removal deletes every tenth rule.
use serde::Serialize;
use spars::{
    ByteOffset, CodePointOffset, Doc, Greedy, Predicate, Repetition, Token, TokenAttribute,
    TokenConstraint, TokenMatch, TokenMatchOptions, TokenMatcher, TokenPattern, TokenPatternItem,
    TokenRuleOptions,
};
use std::{hint::black_box, sync::OnceLock, time::Instant};

static VOCABULARY: OnceLock<usize> = OnceLock::new();

#[derive(Serialize)]
struct Snapshot<'a> {
    format_version: u32,
    document: Storage<'a>,
}
#[derive(Serialize)]
struct Storage<'a> {
    text: &'a str,
    tokens: &'a [Token],
}

#[derive(Clone, Copy, PartialEq)]
enum Mix {
    Indexed,
    Mixed,
    Unindexed,
    Branching,
    AnyStar,
    AnyStarOne,
}

#[derive(Clone, Copy, PartialEq)]
enum Search {
    Plain,
    Alignments,
}

fn search(matcher: &TokenMatcher, doc: &Doc, mode: Search) -> spars::Result<Vec<TokenMatch>> {
    match mode {
        Search::Plain => matcher.find_matches(doc),
        Search::Alignments => {
            let mut options = TokenMatchOptions::default();
            options.alignments = true;
            matcher.find_matches_with(doc, options)
        }
    }
}

fn doc(words: &[String]) -> Doc {
    let text = words.join(" ");
    let mut tokens = Vec::with_capacity(words.len());
    let (mut start, mut cp) = (0, 0);
    for (i, word) in words.iter().enumerate() {
        let mut token = Token::new(
            ByteOffset(start),
            ByteOffset(start + word.len()),
            CodePointOffset(cp),
            word.clone(),
        );
        token.whitespace = i + 1 < words.len();
        tokens.push(token);
        start += word.len() + 1;
        cp += word.chars().count() + 1;
    }
    let snapshot = Snapshot {
        format_version: 1,
        document: Storage {
            text: &text,
            tokens: &tokens,
        },
    };
    Doc::from_json(&serde_json::to_string(&snapshot).unwrap()).unwrap()
}

fn word(i: usize) -> String {
    format!("w{}", i % VOCABULARY.get().copied().unwrap_or(200))
}

fn item(
    attribute: TokenAttribute,
    predicate: Predicate,
    repetition: Repetition,
) -> TokenPatternItem {
    TokenPatternItem {
        constraints: vec![TokenConstraint {
            attribute,
            predicate,
        }],
        repetition,
    }
}

fn equals(attribute: TokenAttribute, value: String) -> TokenPatternItem {
    item(attribute, Predicate::Equals { value }, Repetition::Once)
}

// Patterns whose first item has an exact `Text` or `Lower` value.
fn indexed(i: usize) -> TokenPattern {
    let tokens = match i % 4 {
        0 => vec![equals(TokenAttribute::Text, word(i * 13))],
        1 => vec![equals(TokenAttribute::Lower, word(i * 17))],
        2 => vec![
            equals(TokenAttribute::Text, word(i * 13)),
            equals(TokenAttribute::Text, word(i * 31 + 1)),
        ],
        _ => vec![item(
            TokenAttribute::Text,
            Predicate::In {
                values: vec![word(i * 7), word(i * 7 + 3)],
            },
            Repetition::OneOrMore,
        )],
    };
    TokenPattern { tokens }
}

// Patterns whose first item can match many different tokens or no token at all.
fn unindexed(i: usize) -> TokenPattern {
    let tokens = match i % 4 {
        0 => vec![
            item(
                TokenAttribute::Text,
                Predicate::NotIn {
                    values: vec![word(i * 11)],
                },
                Repetition::Once,
            ),
            equals(TokenAttribute::Text, word(i * 29 + 5)),
        ],
        1 => vec![
            item(
                TokenAttribute::Text,
                Predicate::Equals { value: word(i * 3) },
                Repetition::Optional,
            ),
            equals(TokenAttribute::Text, word(i * 23 + 2)),
        ],
        2 => vec![
            item(
                TokenAttribute::Text,
                Predicate::Equals { value: word(i * 5) },
                Repetition::Negated,
            ),
            equals(TokenAttribute::Lower, word(i * 19 + 4)),
        ],
        _ => vec![
            item(
                TokenAttribute::Text,
                Predicate::Equals { value: word(i) },
                Repetition::ZeroOrMore,
            ),
            equals(TokenAttribute::Text, word(i * 37 + 6)),
        ],
    };
    TokenPattern { tokens }
}

// Nine optional items on two words each, then one required word: many paths through each
// pattern meet at the same state, which is where the search merges them.
fn branching(i: usize) -> TokenPattern {
    let mut tokens: Vec<TokenPatternItem> = (0..9)
        .map(|j| {
            item(
                TokenAttribute::Text,
                Predicate::In {
                    values: vec![word(i + j), word(i + j + 1)],
                },
                Repetition::Optional,
            )
        })
        .collect();
    tokens.push(equals(TokenAttribute::Text, word(i * 3 + 2)));
    TokenPattern { tokens }
}

// Any number of any tokens, then `between` single any-token items, then a word no document
// contains.
fn any_star(i: usize, between: usize) -> TokenPattern {
    let any = |repetition| TokenPatternItem {
        constraints: Vec::new(),
        repetition,
    };
    let mut tokens = vec![any(Repetition::ZeroOrMore)];
    tokens.extend((0..between).map(|_| any(Repetition::Once)));
    tokens.push(equals(TokenAttribute::Text, format!("absent{i}")));
    TokenPattern { tokens }
}

// The middle sample, or the mean of the two middle samples for an even count.
fn median(samples: &mut [f64]) -> f64 {
    samples.sort_by(f64::total_cmp);
    let middle = samples.len() / 2;
    if samples.len() % 2 == 0 {
        (samples[middle - 1] + samples[middle]) / 2.0
    } else {
        samples[middle]
    }
}

// FNV-1a over the ordered matches and any alignments, so two builds can be checked for identical
// output; matches without alignments hash as they did before alignments existed.
fn fingerprint(matches: &[TokenMatch]) -> String {
    let mut hash: u64 = 0xcbf2_9ce4_8422_2325;
    for m in matches {
        let alignments = m
            .alignments
            .iter()
            .flatten()
            .flat_map(|item| item.0.to_le_bytes());
        for byte in m
            .rule
            .bytes()
            .chain(m.start.0.to_le_bytes())
            .chain(m.end.0.to_le_bytes())
            .chain(alignments)
        {
            hash ^= u64::from(byte);
            hash = hash.wrapping_mul(0x0100_0000_01b3);
        }
    }
    format!("{hash:016x}")
}

fn main() -> Result<(), Box<dyn std::error::Error>> {
    let args: Vec<String> = std::env::args().skip(1).collect();
    let usage = "usage: token_matcher_benchmark TOKENS PATTERNS MIX REPEATS [VOCABULARY [GREEDY_RULES [SEARCH]]]";
    let (length, count, mix, repeats) = match &args[..] {
        [length, count, mix, repeats, ..] if args.len() <= 7 => (length, count, mix, repeats),
        _ => return Err(usage.into()),
    };
    let vocabulary: usize = args.get(4).map_or(Ok(200), |value| value.parse())?;
    let greedy_rules: usize = args.get(5).map_or(Ok(0), |value| value.parse())?;
    let mode = match args.get(6).map_or("plain", String::as_str) {
        "plain" => Search::Plain,
        "alignments" => Search::Alignments,
        _ => return Err("SEARCH must be plain or alignments".into()),
    };
    if vocabulary == 0 {
        return Err("VOCABULARY must be positive".into());
    }
    VOCABULARY
        .set(vocabulary)
        .map_err(|_| "vocabulary already set")?;
    let (length, count, repeats): (usize, usize, usize) =
        (length.parse()?, count.parse()?, repeats.parse()?);
    let mix = match mix.as_str() {
        "indexed" => Mix::Indexed,
        "mixed" => Mix::Mixed,
        "unindexed" => Mix::Unindexed,
        "branching" => Mix::Branching,
        "any-star" => Mix::AnyStar,
        "any-star-one" => Mix::AnyStarOne,
        _ => {
            return Err(
                "MIX must be indexed, mixed, unindexed, branching, any-star or any-star-one".into(),
            )
        }
    };
    if repeats == 0 {
        return Err("REPEATS must be positive".into());
    }
    // A deterministic, non-repeating-looking word sequence.
    let words: Vec<String> = (0..length).map(|i| word(i * 7919 % 9973)).collect();
    let input = doc(&words);
    let patterns: Vec<TokenPattern> = (0..count)
        .map(|i| match mix {
            Mix::Indexed => indexed(i),
            Mix::Unindexed => unindexed(i),
            Mix::Branching => branching(i),
            Mix::AnyStar => any_star(i, 0),
            Mix::AnyStarOne => any_star(i, 1),
            Mix::Mixed if i % 2 == 0 => indexed(i / 2),
            Mix::Mixed => unindexed(i / 2),
        })
        .collect();
    let names: Vec<String> = (0..count).map(|i| format!("r{i}")).collect();

    let start = Instant::now();
    let mut matcher = TokenMatcher::new();
    for (i, (name, pattern)) in names.iter().zip(&patterns).enumerate() {
        if i < greedy_rules {
            let mut options = TokenRuleOptions::default();
            options.greedy = Some(Greedy::Longest);
            matcher.add_with(name.clone(), vec![pattern.clone()], options)?;
        } else {
            matcher.add(name.clone(), vec![pattern.clone()])?;
        }
    }
    let add_ms = start.elapsed().as_secs_f64() * 1e3;

    let matches = search(&matcher, &input, mode)?;
    let mut samples: Vec<f64> = (0..repeats)
        .map(|_| {
            let start = Instant::now();
            black_box(search(&matcher, black_box(&input), mode).unwrap());
            start.elapsed().as_secs_f64() * 1e3
        })
        .collect();
    let find_ms = median(&mut samples);

    let start = Instant::now();
    for name in names.iter().step_by(10) {
        matcher.remove(name)?;
    }
    let remove_ms = start.elapsed().as_secs_f64() * 1e3;
    let after_removal = search(&matcher, &input, mode)?;

    println!(
        "{}",
        serde_json::json!({
            "tokens": length, "patterns": count, "mix": args[2], "repeats": repeats,
            "vocabulary": vocabulary, "greedy_rules": greedy_rules,
            "search": args.get(6).map_or("plain", String::as_str),
            "matches": matches.len(), "fingerprint": fingerprint(&matches),
            "matches_after_removal": after_removal.len(),
            "fingerprint_after_removal": fingerprint(&after_removal),
            "add_ms": add_ms, "find_ms": find_ms,
            "find_min_ms": samples[0], "find_max_ms": samples[samples.len() - 1],
            "remove_ms": remove_ms,
        })
    );
    Ok(())
}
