//! Runs the pattern `a* a* b` over the document `a a b`, once without and once with
//! alignments, and prints the options each call received and the matches or error it returned.
//!
//! Usage: `cargo run -p spars-nlp --example token_match_alignments`.
use spars::{Doc, TokenMatchOptions, TokenMatcher, TokenPattern};

fn main() -> spars::Result<()> {
    let doc = words_doc(&["a", "a", "b"])?;
    let pattern: TokenPattern = serde_json::from_str(
        r#"{"tokens": [
            {"constraints": [{"attribute": "text", "predicate": {"kind": "equals", "value": "a"}}],
             "repetition": {"kind": "zero_or_more"}},
            {"constraints": [{"attribute": "text", "predicate": {"kind": "equals", "value": "a"}}],
             "repetition": {"kind": "zero_or_more"}},
            {"constraints": [{"attribute": "text", "predicate": {"kind": "equals", "value": "b"}}],
             "repetition": {"kind": "once"}}
        ]}"#,
    )?;
    let mut matcher = TokenMatcher::new();
    matcher.add("R", vec![pattern])?;

    for alignments in [false, true] {
        let mut options = TokenMatchOptions::default();
        options.alignments = alignments;
        println!("options: {options:?}");
        match matcher.find_matches_with(&doc, options) {
            Ok(matches) => {
                for found in matches {
                    println!("  match: {found:?}");
                }
            }
            Err(error) => println!("  error: {error}"),
        }
    }
    Ok(())
}

/// A document of `words` separated by single spaces, with no annotation.
fn words_doc(words: &[&str]) -> spars::Result<Doc> {
    let text = words.join(" ");
    let mut start = 0;
    let tokens: Vec<serde_json::Value> = words
        .iter()
        .map(|word| {
            let end = start + word.len();
            let token = serde_json::json!({
                "start": start, "end": end, "idx": start,
                "whitespace": end < text.len(), "norm": word,
            });
            start = end + 1;
            token
        })
        .collect();
    Doc::from_json(
        &serde_json::json!({"format_version": 1, "document": {"text": text, "tokens": tokens}})
            .to_string(),
    )
}
