use super::*;

/// A search's paths over a long document: a few paths that live to the end and move through
/// several pattern items, and at every token a few branches that close a run and then fail.
/// Reclaiming between tokens must keep the store near the size of what the live paths reach,
/// and must leave each live path's alignments as an independent per-token record has them.
#[test]
fn reclaim_frees_runs_of_failed_paths_and_keeps_live_alignments_exact() {
    const TOKENS: usize = 10_000;
    const LIVE: usize = 3;
    const FAILING_PER_TOKEN: usize = 5;
    // Each live path moves to its next item every `STRIDES[index]` tokens, up to item 19. The
    // first closes several runs between reclaim passes, so a pass moves runs that link to
    // each other.
    const STRIDES: [usize; LIVE] = [2, 50, 150];
    let item_at = |index: usize, token: usize| (token / STRIDES[index]).min(19);
    let state = State {
        pattern: 0,
        node: 0,
        start: 0,
    };
    let mut arena = PathArena::default();
    let mut live: Vec<(State, RunPath)> = vec![(state, arena.root()); LIVE];
    let mut records: Vec<Vec<PatternItemIndex>> = vec![Vec::new(); LIVE];
    let mut peak = 0;
    let mut passes = 0;
    for token in 0..TOKENS {
        for (index, (_, path)) in live.iter_mut().enumerate() {
            let item = item_at(index, token);
            *path = arena.consume(*path, item);
            records[index].push(PatternItemIndex(item));
        }
        for failing in 0..FAILING_PER_TOKEN {
            // An item no live path uses, so each branch closes its parent's open run.
            arena.consume(live[failing % LIVE].1, 20);
        }
        peak = peak.max(arena.runs.len());
        let before = arena.runs.len();
        arena.reclaim(&mut live);
        if arena.runs.len() < before {
            passes += 1;
        }
        for (index, (_, path)) in live.iter().enumerate() {
            assert_eq!(
                arena.alignments(*path, token + 1).as_deref(),
                Some(records[index].as_slice()),
                "live path {index} after token {token}"
            );
        }
    }
    // The live paths reach at most 20 closed runs each. Without reclaiming the store would
    // hold a run for every failing branch, 50,000 in all.
    assert!(passes > 100, "{passes} reclaim passes");
    assert!(peak < 400, "the store peaked at {peak} runs");
}
