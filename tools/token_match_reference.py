"""Freeze Token Matcher expectations from the pinned official spaCy runtime."""
import argparse
from collections.abc import Iterator
from dataclasses import asdict, dataclass
from enum import StrEnum
import hashlib
import json
from itertools import product
from pathlib import Path
from typing import Literal

import spacy
import thinc
from spacy.matcher import Matcher
from spacy.tokens import Doc as make_doc

from dependency_match_reference import (
    Comparison, FLAG_PIPELINE_TEXT, FLAG_WORDS, MORE_FLAG_PIPELINE_TEXT, MORE_FLAG_WORDS, more_flag_constraints, LENGTH_PIPELINE_TEXT, LENGTH_WORDS, Compare, length_constraints, LOWER_PIPELINE_TEXT, LOWER_WORDS, Constraint, Equals, Flag,
    Membership, OfficialValue, Versions, attribute_name, official_attrs, flag_constraints, lower_constraints, require_pinned_unicode,
    IntegerMembership, SET_PIPELINE_TEXT, SET_WORDS, set_constraints, set_document,
)
from reference_types import Doc, Language, SpanRecord, TokenRecord, span_records, token_records


@dataclass(frozen=True)
class Repetition:
    kind: Literal['once', 'optional', 'zero_or_more', 'one_or_more', 'negated'] = 'once'


@dataclass(frozen=True)
class Range:
    min: int
    max: int | None
    kind: Literal['range'] = 'range'


@dataclass(frozen=True)
class Item:
    constraints: list[Constraint]
    repetition: Repetition | Range = Repetition()


@dataclass(frozen=True)
class Pattern:
    tokens: list[Item]


@dataclass(frozen=True)
class Rule:
    name: str
    patterns: list[Pattern]


@dataclass(frozen=True)
class Match:
    rule: str
    start: int
    end: int


@dataclass(frozen=True)
class Case:
    id: str
    text: str
    tokens: list[TokenRecord]
    sentences: list[SpanRecord]
    entities: list[SpanRecord]
    noun_chunks: list[SpanRecord]
    rules: list[Rule]
    expected: list[Match]


@dataclass(frozen=True)
class Fixture:
    versions: Versions
    model: str
    source_sha256: str
    cases: list[Case]


class Greedy(StrEnum):
    """The `greedy` values `Matcher.add` accepts, spelled as spaCy spells them."""
    FIRST = 'FIRST'
    LONGEST = 'LONGEST'


@dataclass(frozen=True)
class GreedyRule(Rule):
    """One `Matcher.add` call. `greedy` is the filter passed to it; `None` passes none, which
    also clears a filter that an earlier call set for the same name."""
    greedy: Greedy | None


@dataclass(frozen=True)
class GreedyCase(Case):
    """`expected` is the official result of the registrations in `rules`. `unfiltered` is the
    official result of the same registrations made without `greedy`."""
    unfiltered: list[Match]


def official(pattern: Pattern) -> list[dict[str, OfficialValue]]:
    result: list[dict[str, OfficialValue]] = []
    for item in pattern.tokens:
        attrs = official_attrs(item.constraints)
        repeat = item.repetition
        if isinstance(repeat, Range):
            if repeat.min < 0 or (repeat.max is not None and repeat.max < repeat.min):
                raise ValueError('Invalid repetition range')
            attrs['OP'] = '{' + str(repeat.min) + ',' + ('' if repeat.max is None else str(repeat.max)) + '}'
        elif repeat.kind != 'once':
            attrs['OP'] = {'once': '1', 'optional': '?', 'zero_or_more': '*', 'one_or_more': '+', 'negated': '!'}[repeat.kind]
        result.append(attrs)
    return result


def word(text: str, repeat: Repetition | Range = Repetition()) -> Item:
    return Item([Constraint('text', Equals(text))], repeat)


def rules() -> list[Rule]:
    result = [Rule(kind, [Pattern([word('a', Repetition(kind))])]) for kind in ('once', 'optional', 'zero_or_more', 'one_or_more', 'negated')]
    for low, high in [(0, 0), (0, 2), (1, 1), (1, 3), (2, 3), (2, None)]:
        result.append(Rule(f'range_{low}_{high}', [Pattern([word('a', Range(low, high))])]))
    for name, items in [
        ('optional_pair', [word('a', Repetition('optional')), word('a', Repetition('optional'))]),
        ('star_pair', [word('a', Repetition('zero_or_more')), word('a', Repetition('zero_or_more'))]),
        ('plus_then_b', [word('a', Repetition('one_or_more')), word('b')]),
        ('a_then_optional_b', [word('a'), word('b', Repetition('optional'))]),
        ('optional_a_then_b', [word('a', Repetition('optional')), word('b')]),
        ('star_a_then_b', [word('a', Repetition('zero_or_more')), word('b')]),
        ('a_negated_b', [word('a'), word('b', Repetition('negated'))]),
        ('wildcard', [Item([])]),
        ('never_negated_wildcard', [Item([], Repetition('negated'))]),
        ('conjunction', [Item([Constraint('text', Equals('a')), Constraint('lemma', Equals('a'))])]),
    ]:
        result.append(Rule(name, [Pattern(items)]))
    duplicate = Pattern([word('a')])
    result.extend([Rule('duplicates', [duplicate, duplicate]), Rule('later', [Pattern([word('b')])]), Rule('duplicates', [Pattern([word('a'), word('b')]), duplicate])])
    for attr, value in [('text', 'a'), ('norm', 'a'), ('lemma', 'a'), ('pos', 'NOUN'), ('tag', 'NN'), ('dep', 'ROOT'), ('morphology', 'Number=Sing')]:
        for predicate in [Equals(value), Membership('in', [value]), Membership('not_in', [value])]:
            result.append(Rule(f'{attr}_{predicate.kind}', [Pattern([Item([Constraint(attribute_name(attr), predicate)])])]))
    result.extend([
        Rule('morph_superset', [Pattern([Item([Constraint('morphology', Membership('morph_superset', ['Case=Nom']))])])]),
        Rule('morph_intersects', [Pattern([Item([Constraint('morphology', Membership('morph_intersects', ['Case=Nom', 'Number=Sing']))])])]),
        Rule('empty_membership', [Pattern([Item([Constraint('text', Membership('in', []))])])]),
    ])
    return result


def case(nlp: Language, case_id: str, text: str, doc: Doc, patterns: list[Rule] | None = None) -> Case:
    if patterns is None:
        patterns = rules()
    matcher = Matcher(nlp.vocab, validate=True)
    for rule in patterns:
        matcher.add(rule.name, [official(pattern) for pattern in rule.patterns])
    return Case(case_id, text, token_records(doc, text), span_records(doc.sents), [], [], patterns, named(nlp, matcher(doc)))


def named(nlp: Language, matches: list[tuple[int, int, int]]) -> list[Match]:
    return [Match(nlp.vocab.strings[key], start, end) for key, start, end in matches]


def exhaustive_rules() -> list[Rule]:
    repetitions = [Repetition(kind) for kind in ('once', 'optional', 'zero_or_more', 'one_or_more', 'negated')]
    return [Rule('_'.join(repeat.kind for repeat in sequence), [Pattern([word('a', repeat) for repeat in sequence])])
            for length in range(1, 4) for sequence in product(repetitions, repeat=length)]


def branching_rules() -> list[Rule]:
    result: list[Rule] = []
    for length in (9, 16):
        for alternating in (False, True):
            items = [word('a', Repetition('zero_or_more' if alternating and index % 2 else 'optional')) for index in range(length)]
            name = f'branching_{length}_{alternating}'
            result.append(Rule(name, [Pattern(items)]))
            result.append(Rule(name + '_failing_tail', [Pattern([*items, word('missing')])]))
    return result


def lower(value: str, repeat: Repetition | Range = Repetition()) -> Item:
    return Item([Constraint('lower', Equals(value))], repeat)


def lower_rules() -> list[Rule]:
    result = [Rule(name, [Pattern([Item([constraint])])]) for name, constraint in lower_constraints()]
    articles = Membership('in', ['the', 'ritz'])
    for name, items in [
        ('the_ritz', [lower('the'), lower('ritz')]),
        ('the_ritz_plus', [lower('the'), lower('ritz', Repetition('one_or_more'))]),
        ('optional_the_ritz', [lower('the', Repetition('optional')), lower('ritz')]),
        ('not_the_then_ritz', [lower('the', Repetition('negated')), lower('ritz')]),
        ('articles_range', [Item([Constraint('lower', articles)], Range(1, 3))]),
        ('conjunction', [Item([Constraint('lower', Equals('the')), Constraint('text', Equals('THE'))])]),
        ('uppercase_value', [lower('THE'), lower('RITZ')]),
    ]:
        result.append(Rule(name, [Pattern(items)]))
    return result


def generate_lower(nlp: Language) -> Fixture:
    require_pinned_unicode()
    patterns = lower_rules()
    cases: list[Case] = []
    for case_id, words in [('lower-variants', LOWER_WORDS), ('lower-phrases', ['The', 'RITZ', 'met', 'THE', 'Ritz', 'ritz', 'hotel'])]:
        count = len(words)
        doc = make_doc(nlp.vocab, words=words, spaces=[index + 1 < count for index in range(count)],
                       heads=[0] * count, deps=['ROOT'] + ['dep'] * (count - 1))
        cases.append(case(nlp, case_id, ' '.join(words), doc, patterns))
    cases.append(case(nlp, 'lower-pipeline', LOWER_PIPELINE_TEXT, nlp(LOWER_PIPELINE_TEXT), patterns))
    cases.append(case(nlp, 'lower-empty', '', make_doc(nlp.vocab, words=[]), patterns))
    source = Path(spacy.__file__).parent / 'matcher' / 'matcher.pyx'
    return Fixture(Versions(spacy.__version__, thinc.__version__), 'en_core_web_md 3.8.0', hashlib.sha256(source.read_bytes()).hexdigest(), cases)


def flag(attribute: str, value: bool, repeat: Repetition | Range = Repetition()) -> Item:
    return Item([Constraint(attribute_name(attribute), Flag(value))], repeat)


def flag_rules() -> list[Rule]:
    result = [Rule(name, [Pattern([Item([constraint])])]) for name, constraint in flag_constraints()]
    for name, items in [
        ('numbers', [flag('like_num', True, Repetition('one_or_more'))]),
        ('punct_then_word', [flag('is_punct', True), flag('is_punct', False)]),
        ('not_number_then_number', [flag('like_num', True, Repetition('negated')), flag('like_num', True)]),
        ('space_optional_digit', [flag('is_space', True, Repetition('optional')), flag('is_digit', True)]),
        ('alpha_hello', [Item([Constraint('is_alpha', Flag(True)), Constraint('lower', Equals('hello'))])]),
        ('number_not_alpha', [Item([Constraint('is_alpha', Flag(False)), Constraint('like_num', Flag(True))])]),
        ('number_word', [Item([Constraint('is_alpha', Flag(True)), Constraint('like_num', Flag(True))])]),
    ]:
        result.append(Rule(name, [Pattern(items)]))
    return result


def generate_flags(nlp: Language) -> Fixture:
    require_pinned_unicode()
    patterns = flag_rules()
    count = len(FLAG_WORDS)
    words = make_doc(nlp.vocab, words=FLAG_WORDS, spaces=[index + 1 < count for index in range(count)],
                     heads=[0] * count, deps=['ROOT'] + ['dep'] * (count - 1))
    cases = [case(nlp, 'flag-words', ' '.join(FLAG_WORDS), words, patterns),
             case(nlp, 'flag-pipeline', FLAG_PIPELINE_TEXT, nlp(FLAG_PIPELINE_TEXT), patterns),
             case(nlp, 'flag-empty', '', make_doc(nlp.vocab, words=[]), patterns)]
    source = Path(spacy.__file__).parent / 'matcher' / 'matcher.pyx'
    return Fixture(Versions(spacy.__version__, thinc.__version__), 'en_core_web_md 3.8.0', hashlib.sha256(source.read_bytes()).hexdigest(), cases)


def length(operator: Comparison, value: int | float, repeat: Repetition | Range = Repetition()) -> Item:
    return Item([Constraint('length', Compare(operator, value))], repeat)


def length_rules() -> list[Rule]:
    result = [Rule(name, [Pattern([Item(constraints)])]) for name, constraints in length_constraints()]
    for name, items in [
        ('long_run', [length('>=', 3, Repetition('one_or_more'))]),
        ('not_single_then_long', [length('==', 1, Repetition('negated')), length('>', 4)]),
        ('short_then_optional_long', [length('<=', 2), length('>=', 4, Repetition('optional'))]),
        ('length_range', [length('!=', 1, Range(2, 3))]),
    ]:
        result.append(Rule(name, [Pattern(items)]))
    return result


def generate_length(nlp: Language) -> Fixture:
    require_pinned_unicode()
    patterns = length_rules()
    count = len(LENGTH_WORDS)
    words = make_doc(nlp.vocab, words=LENGTH_WORDS, spaces=[index + 1 < count for index in range(count)],
                     heads=[0] * count, deps=['ROOT'] + ['dep'] * (count - 1))
    cases = [case(nlp, 'length-words', ' '.join(LENGTH_WORDS), words, patterns),
             case(nlp, 'length-pipeline', LENGTH_PIPELINE_TEXT, nlp(LENGTH_PIPELINE_TEXT), patterns),
             case(nlp, 'length-empty', '', make_doc(nlp.vocab, words=[]), patterns)]
    source = Path(spacy.__file__).parent / 'matcher' / 'matcher.pyx'
    return Fixture(Versions(spacy.__version__, thinc.__version__), 'en_core_web_md 3.8.0', hashlib.sha256(source.read_bytes()).hexdigest(), cases)


def more_flag_rules() -> list[Rule]:
    result = [Rule(name, [Pattern([Item(constraints)])]) for name, constraints in more_flag_constraints()]
    for name, items in [
        ('bracketed_words', [flag('is_left_punct', True), flag('is_alpha', True, Repetition('one_or_more')), flag('is_right_punct', True)]),
        ('stop_then_title', [flag('is_stop', True), flag('is_title', True)]),
        ('not_stop_then_upper', [flag('is_stop', True, Repetition('negated')), flag('is_upper', True)]),
        ('currency_then_number', [flag('is_currency', True), flag('like_num', True, Repetition('optional'))]),
    ]:
        result.append(Rule(name, [Pattern(items)]))
    return result


def generate_more_flags(nlp: Language) -> Fixture:
    require_pinned_unicode()
    patterns = more_flag_rules()
    count = len(MORE_FLAG_WORDS)
    words = make_doc(nlp.vocab, words=MORE_FLAG_WORDS, spaces=[index + 1 < count for index in range(count)],
                     heads=[0] * count, deps=['ROOT'] + ['dep'] * (count - 1))
    cases = [case(nlp, 'more-flag-words', ' '.join(MORE_FLAG_WORDS), words, patterns),
             case(nlp, 'more-flag-pipeline', MORE_FLAG_PIPELINE_TEXT, nlp(MORE_FLAG_PIPELINE_TEXT), patterns),
             case(nlp, 'more-flag-empty', '', make_doc(nlp.vocab, words=[]), patterns)]
    source = Path(spacy.__file__).parent / 'matcher' / 'matcher.pyx'
    return Fixture(Versions(spacy.__version__, thinc.__version__), 'en_core_web_md 3.8.0', hashlib.sha256(source.read_bytes()).hexdigest(), cases)


def set_rules() -> list[Rule]:
    result = [Rule(name, [Pattern([Item(constraints)])]) for name, constraints in set_constraints()]
    plural = Constraint('morphology', Membership('is_superset', ['Number=Plur']))
    short = Constraint('length', IntegerMembership('is_subset_integers', [1, 2, 3]))
    for name, items in [
        ('determiner_then_plural', [Item([Constraint('pos', Membership('is_subset', ['DET']))]), Item([plural])]),
        ('short_run', [Item([short], Repetition('one_or_more'))]),
        ('not_plural_then_adverb', [Item([plural], Repetition('negated')),
                                    Item([Constraint('tag', Membership('intersects', ['RB']))])]),
        ('optional_lower_then_noun', [Item([Constraint('lower', Membership('intersects', ['the', 'who']))], Repetition('optional')),
                                      Item([Constraint('pos', Membership('is_superset', ['NOUN']))])]),
        ('bounded_any_superset', [Item([Constraint('lemma', Membership('is_superset', []))], Range(2, 3))]),
    ]:
        result.append(Rule(name, [Pattern(items)]))
    return result


def generate_sets(nlp: Language) -> Fixture:
    require_pinned_unicode()
    patterns = set_rules()
    # Documents first; see generate_sets in dependency_match_reference.
    annotated, pipeline, empty = set_document(nlp), nlp(SET_PIPELINE_TEXT), make_doc(nlp.vocab, words=[])
    cases = [case(nlp, 'set-annotated', ' '.join(SET_WORDS), annotated, patterns),
             case(nlp, 'set-pipeline', SET_PIPELINE_TEXT, pipeline, patterns),
             case(nlp, 'set-empty', '', empty, patterns)]
    source = Path(spacy.__file__).parent / 'matcher' / 'matcher.pyx'
    return Fixture(Versions(spacy.__version__, thinc.__version__), 'en_core_web_md 3.8.0', hashlib.sha256(source.read_bytes()).hexdigest(), cases)


def noun_document(nlp: Language, words: list[str]) -> Doc:
    """A document of single-space-separated words, each annotated as a noun attached to the first."""
    length = len(words)
    return make_doc(nlp.vocab, words=words, spaces=[index + 1 < length for index in range(length)],
                    heads=[0] * length, deps=['ROOT' if index == 0 else 'dep' for index in range(length)],
                    pos=['NOUN'] * length, tags=['NN'] * length, lemmas=words, morphs=[''] * length)


def binary_words() -> Iterator[list[str]]:
    """Every sequence of `a` and `b` up to four tokens long, shortest first."""
    for length in range(5):
        for sequence in product(('a', 'b'), repeat=length):
            yield list(sequence)


def generate_exhaustive(nlp: Language, branching: bool = False) -> Fixture:
    patterns = branching_rules() if branching else exhaustive_rules()
    cases: list[Case] = []
    for words in binary_words():
        cases.append(case(nlp, 'binary-' + (''.join(words) or 'empty'), ' '.join(words), noun_document(nlp, words), patterns))
    source = Path(spacy.__file__).parent / 'matcher' / 'matcher.pyx'
    return Fixture(Versions(spacy.__version__, thinc.__version__), 'en_core_web_md 3.8.0', hashlib.sha256(source.read_bytes()).hexdigest(), cases)


def greedy_sequence_rules() -> list[GreedyRule]:
    """Every pattern of one or two items, the first on `a` and the second on `a` or `b`, with
    each of the five basic repetition operators, registered once per filter. Then `a`, any
    token and `b` with each operator: there a short span can start before a longer one that
    overlaps it, so the two filters keep different spans."""
    repetitions = [Repetition(kind) for kind in ('once', 'optional', 'zero_or_more', 'one_or_more', 'negated')]
    # Each item is its repetition and the token text it requires; `None` accepts any token.
    sequences: list[list[tuple[Repetition, str | None]]] = [[(first, 'a')] for first in repetitions]
    sequences.extend([(first, 'a'), (second, text)] for first in repetitions for text in ('a', 'b') for second in repetitions)
    sequences.extend([(Repetition(), 'a'), (Repetition(), None), (third, 'b')] for third in repetitions)
    return [GreedyRule(greedy.value.lower() + ''.join(f'_{text or "any"}-{repeat.kind}' for repeat, text in sequence),
                       [Pattern([Item([], repeat) if text is None else word(text, repeat) for repeat, text in sequence])], greedy)
            for sequence in sequences for greedy in Greedy]


def greedy_interaction_rules() -> list[GreedyRule]:
    """Registrations in `Matcher.add` order that exercise how filtered and unfiltered rules
    interact: result order, overlaps, ties, several patterns per rule and repeated registration."""
    optional, star, plus, negated = Repetition('optional'), Repetition('zero_or_more'), Repetition('one_or_more'), Repetition('negated')
    run = Pattern([word('a', plus)])
    pair = Pattern([word('a'), word('a')])
    result = [
        # Rules without a filter sit between filtered rules: spaCy lists their matches first.
        GreedyRule('run_longest', [run], Greedy.LONGEST),
        GreedyRule('plain_a', [Pattern([word('a')])], None),
        GreedyRule('run_first', [run], Greedy.FIRST),
        GreedyRule('plain_b', [Pattern([word('b')])], None),
        # The filter is applied per rule name, so another name keeps the same spans.
        GreedyRule('run_longest_again', [run], Greedy.LONGEST),
    ]
    patterns: list[tuple[str, list[Pattern]]] = [
        # Equally long overlapping spans: the earlier one wins under both filters.
        ('pair', [pair]),
        # A short span that starts first overlaps a longer one that starts later, so the two
        # filters keep different spans.
        ('early_short_late_long', [Pattern([word('a'), word('a'), word('b', star)])]),
        ('chain', [Pattern([word('a'), word('b')]), Pattern([word('b'), word('c'), word('d')])]),
        # On `a b d` spaCy finds `b d` before the equally long `a b`, which starts earlier:
        # LONGEST prefers the earlier start, not the span found first.
        ('found_late_start_first', [Pattern([word('a'), word('b', star), word('c', star)]), Pattern([word('b'), word('d')])]),
        # Several patterns under one name compete in one filter pass.
        ('nested', [Pattern([word('a')]), Pattern([word('a'), word('a'), word('a')])]),
        ('touching', [Pattern([word('a'), word('b')]), Pattern([word('b'), word('a')])]),
        ('duplicate_patterns', [pair, pair]),
        ('range_1_2', [Pattern([word('a', Range(1, 2))])]),
        ('range_2_open', [Pattern([word('a', Range(2, None))])]),
        ('range_0_0_then_b', [Pattern([word('a', Range(0, 0)), word('b')])]),
        # Patterns that can match no tokens: spaCy never returns the empty span.
        ('optional_pair', [Pattern([word('a', optional), word('a', optional)])]),
        ('star_pair', [Pattern([word('a', star), word('a', star)])]),
        ('a_not_b', [Pattern([word('a'), word('b', negated)])]),
        ('any', [Pattern([Item([])])]),
        ('any_pair', [Pattern([Item([]), Item([])])]),
        ('any_run', [Pattern([Item([], plus)])]),
        ('never', [Pattern([word('missing', plus)])]),
        ('proper_nouns', [Pattern([Item([Constraint('pos', Equals('PROPN'))], plus)])]),
        ('proper_noun_then_any', [Pattern([Item([Constraint('pos', Equals('PROPN'))]), Item([], optional)])]),
    ]
    for name, alternatives in patterns:
        result.extend(GreedyRule(f'{name}_{greedy.value.lower()}', alternatives, greedy) for greedy in Greedy)
    # A later registration replaces the filter for every pattern of that name, earlier ones
    # included. Its own patterns join the same filter pass: `a b a` and `a a b` add spans that
    # displace spans of the earlier `a+`.
    result.extend([
        GreedyRule('filter_then_none', [run], Greedy.LONGEST),
        GreedyRule('none_then_filter', [run], None),
        GreedyRule('first_then_longest', [run], Greedy.FIRST),
        GreedyRule('longest_then_first', [run], Greedy.LONGEST),
        GreedyRule('empty_sets_filter', [run], None),
        GreedyRule('empty_clears_filter', [run], Greedy.FIRST),
        GreedyRule('three_registrations', [Pattern([word('a')])], Greedy.LONGEST),
        GreedyRule('filter_then_none', [Pattern([word('b')])], None),
        GreedyRule('none_then_filter', [Pattern([word('b', plus)])], Greedy.FIRST),
        GreedyRule('first_then_longest', [Pattern([word('a'), word('b'), word('a')])], Greedy.LONGEST),
        GreedyRule('longest_then_first', [Pattern([word('a'), word('a'), word('b')])], Greedy.FIRST),
        # A registration without patterns still sets or clears the filter.
        GreedyRule('empty_sets_filter', [], Greedy.LONGEST),
        GreedyRule('empty_clears_filter', [], None),
        GreedyRule('three_registrations', [Pattern([word('b')])], None),
        GreedyRule('three_registrations', [pair], Greedy.FIRST),
    ])
    return result


GREEDY_INTERACTION_WORDS: list[tuple[str, list[str]]] = [
    ('runs', ['a', 'a', 'b', 'a', 'a', 'a']),
    ('chain', ['a', 'b', 'c', 'd']),
    ('discovery-order', ['a', 'b', 'd', 'a', 'b', 'd']),
    ('late-long', ['a', 'a', 'a', 'b', 'b']),
    ('ties', ['a', 'a', 'a', 'a', 'a']),
    ('mixed', ['b', 'a', 'b', 'a', 'a', 'b', 'a', 'c', 'd']),
    ('no-match', ['c', 'c', 'c']),
    ('empty', []),
]
GREEDY_PIPELINE_TEXT = 'Alice Smith met Bob in New York City.'


def greedy_case(nlp: Language, case_id: str, text: str, doc: Doc, registrations: list[GreedyRule]) -> GreedyCase:
    filtered = Matcher(nlp.vocab, validate=True)
    unfiltered = Matcher(nlp.vocab, validate=True)
    for rule in registrations:
        patterns = [official(pattern) for pattern in rule.patterns]
        filtered.add(rule.name, patterns, greedy=rule.greedy)
        unfiltered.add(rule.name, patterns)
    rules: list[Rule] = [*registrations]
    return GreedyCase(case_id, text, token_records(doc, text), span_records(doc.sents), [], [], rules,
                      named(nlp, filtered(doc)), named(nlp, unfiltered(doc)))


def generate_greedy(nlp: Language) -> Fixture:
    sequences, interactions = greedy_sequence_rules(), greedy_interaction_rules()
    cases: list[Case] = []
    for words in binary_words():
        cases.append(greedy_case(nlp, 'greedy-binary-' + (''.join(words) or 'empty'), ' '.join(words), noun_document(nlp, words), sequences))
    for name, words in GREEDY_INTERACTION_WORDS:
        cases.append(greedy_case(nlp, f'greedy-rules-{name}', ' '.join(words), noun_document(nlp, words), interactions))
    cases.append(greedy_case(nlp, 'greedy-rules-pipeline', GREEDY_PIPELINE_TEXT, nlp(GREEDY_PIPELINE_TEXT), interactions))
    source = Path(spacy.__file__).parent / 'matcher' / 'matcher.pyx'
    return Fixture(Versions(spacy.__version__, thinc.__version__), 'en_core_web_md 3.8.0', hashlib.sha256(source.read_bytes()).hexdigest(), cases)


@dataclass(frozen=True)
class AlignedMatch(Match):
    """`alignments[i]` is the index, in the rule's pattern as written, of the item that consumed
    token `start + i`: spaCy's `Matcher(doc, with_alignments=True)`."""
    alignments: list[int]


@dataclass(frozen=True)
class AlignmentCase(Case):
    """`expected` holds `AlignedMatch` values: spaCy's result of the registrations in `rules`
    with `with_alignments=True`. The same call without alignments returns the same matches in
    the same order; the generator checks this."""


# The cases of spaCy's `test_matcher_with_alignments_non_greedy` and
# `test_matcher_with_alignments_greedy_longest` (spacy/tests/matcher/test_matcher_logic.py):
# the document's words are the characters of the first string, the pattern is written in that
# test's notation, and the last value is the test's expectation. The non-greedy test accepts a
# match when its alignments are any of the listed ones; the greedy test checks the first match.
UPSTREAM_NON_GREEDY_ALIGNMENTS: list[tuple[str, str, list[list[int]]]] = [
    ('aaab', 'a* b', [[0, 1], [0, 0, 1], [0, 0, 0, 1], [1]]),
    ('baab', 'b a* b', [[0, 1, 1, 2]]),
    ('aaab', 'a a a b', [[0, 1, 2, 3]]),
    ('aaab', 'a+ b', [[0, 1], [0, 0, 1], [0, 0, 0, 1]]),
    ('aaba', 'a+ b a+', [[0, 1, 2], [0, 0, 1, 2]]),
    ('aabaa', 'a+ b a+', [[0, 1, 2], [0, 0, 1, 2], [0, 0, 1, 2, 2], [0, 1, 2, 2]]),
    ('aaba', 'a+ b a*', [[0, 1], [0, 0, 1], [0, 0, 1, 2], [0, 1, 2]]),
    ('aaaa', 'a*', [[0], [0, 0], [0, 0, 0], [0, 0, 0, 0]]),
    ('baab', 'b a* b b*', [[0, 1, 1, 2]]),
    ('aabb', 'a* b* a*', [[1], [2], [2, 2], [0, 1], [0, 0, 1], [0, 0, 1, 1], [0, 1, 1], [1, 1]]),
    ('aaab', 'a+ a+ a b', [[0, 1, 2, 3]]),
    ('aaab', 'a+ a+ a+ b', [[0, 1, 2, 3]]),
    ('aaab', 'a+ a a b', [[0, 1, 2, 3]]),
    ('aaab', 'a+ a a', [[0, 1, 2]]),
    ('aaab', 'a+ a a?', [[0, 1], [0, 1, 2]]),
    ('aaaa', 'a a a a a?', [[0, 1, 2, 3]]),
    ('aaab', 'a+ a b', [[0, 1, 2], [0, 0, 1, 2]]),
    ('aaab', 'a+ a+ b', [[0, 1, 2], [0, 0, 1, 2]]),
    ('aaab', 'a{2,} b', [[0, 0, 1], [0, 0, 0, 1]]),
    ('aaab', 'a{3} b', [[0, 0, 0, 1]]),
    ('aaab', 'a{2} b', [[0, 0, 1]]),
    ('aaab', 'a{2,3} b', [[0, 0, 1], [0, 0, 0, 1]]),
]
UPSTREAM_GREEDY_LONGEST_ALIGNMENTS: list[tuple[str, str, list[int]]] = [
    ('aaab', 'a* b', [0, 0, 0, 1]),
    ('baab', 'b a* b', [0, 1, 1, 2]),
    ('aaab', 'a a a b', [0, 1, 2, 3]),
    ('aaab', 'a+ b', [0, 0, 0, 1]),
    ('aaba', 'a+ b a+', [0, 0, 1, 2]),
    ('aabaa', 'a+ b a+', [0, 0, 1, 2, 2]),
    ('aaba', 'a+ b a*', [0, 0, 1, 2]),
    ('aaaa', 'a*', [0, 0, 0, 0]),
    ('baab', 'b a* b b*', [0, 1, 1, 2]),
    ('aabb', 'a* b* a*', [0, 0, 1, 1]),
    ('aaab', 'a+ a+ a b', [0, 1, 2, 3]),
    ('aaab', 'a+ a+ a+ b', [0, 1, 2, 3]),
    ('aaab', 'a+ a a b', [0, 1, 2, 3]),
    ('aaab', 'a+ a a', [0, 1, 2]),
    ('aaab', 'a+ a a?', [0, 1, 2]),
    ('aaaa', 'a a a a a?', [0, 1, 2, 3]),
    ('aaab', 'a+ a b', [0, 0, 1, 2]),
    ('aaab', 'a+ a+ b', [0, 0, 1, 2]),
    ('aaab', 'a{2,} b', [0, 0, 0, 1]),
    ('aaab', 'a{,3} b', [0, 0, 0, 1]),
    ('aaab', 'a{2} b', [0, 0, 1]),
    ('aaab', 'a{2,3} b', [0, 0, 0, 1]),
]
# Documents for the long optional patterns of `branching_rules`, where the native search merges
# paths through a per-token cache as well as by state. spaCy's memory for alignments doubles with
# each `a` before `missing` (2.3 GB at ten, 64 GB at seventeen), so the last document stays short
# enough to regenerate on a 16 GB CI runner while running past the nine-item patterns.
ALIGNMENT_BRANCHING_WORDS: list[list[str]] = [['a'] * 8, ['a', 'a', 'b', 'a', 'a', 'a'], ['a'] * 10 + ['missing']]
ALIGNMENT_PIPELINE_TEXTS: list[tuple[str, str]] = [('ordinary', 'Alice saw Bob and Carol.'), ('unicode', 'Zoë sees 👩🏽‍💻 today.'), ('empty', '')]


def upstream_pattern(notation: str) -> Pattern:
    """A pattern in the notation of spaCy's alignment tests: each space-separated part is a
    one-character `ORTH` value followed by nothing, `+`, `*`, `?` or a `{min,max}` range."""
    items: list[Item] = []
    for part in notation.split():
        text, operator = part[0], part[1:]
        match operator:
            case '':
                items.append(word(text))
            case '+':
                items.append(word(text, Repetition('one_or_more')))
            case '*':
                items.append(word(text, Repetition('zero_or_more')))
            case '?':
                items.append(word(text, Repetition('optional')))
            case _ if operator.startswith('{') and operator.endswith('}'):
                low, comma, high = operator[1:-1].partition(',')
                minimum = int(low) if low else 0
                maximum = (int(high) if high else None) if comma else minimum
                items.append(word(text, Range(minimum, maximum)))
            case _:
                raise ValueError(f'Unknown operator in {part!r}')
    return Pattern(items)


def alignment_range_rules() -> list[Rule]:
    """Patterns whose alignments depend on how a range is expanded beside other items, on items
    that take no tokens between others, and on which of a rule's patterns spaCy finds first."""
    star, optional, plus = Repetition('zero_or_more'), Repetition('optional'), Repetition('one_or_more')
    return [
        Rule('range_1_2_range_1_2', [Pattern([word('a', Range(1, 2)), word('a', Range(1, 2))])]),
        Rule('range_0_2_star', [Pattern([word('a', Range(0, 2)), word('a', star)])]),
        Rule('range_2_open_optional', [Pattern([word('a', Range(2, None)), word('a', optional)])]),
        Rule('star_range_1_2', [Pattern([word('a', star), word('a', Range(1, 2))])]),
        Rule('optional_range_0_2_once', [Pattern([word('a', optional), word('a', Range(0, 2)), word('a')])]),
        Rule('range_1_3_plus_b', [Pattern([word('a', Range(1, 3)), word('a', plus), word('b', optional)])]),
        Rule('once_range_0_0_b', [Pattern([word('a'), word('a', Range(0, 0)), word('b')])]),
        Rule('once_range_0_0_star', [Pattern([word('a'), word('b', Range(0, 0)), word('a', star)])]),
        Rule('range_0_0_between_ranges', [Pattern([word('a', Range(1, 2)), word('a', Range(0, 0)), word('a', Range(0, 2))])]),
        Rule('patterns_plus_b_or_once_star_b', [Pattern([word('a', plus), word('b')]), Pattern([word('a'), word('a', star), word('b')])]),
        Rule('patterns_once_star_b_or_plus_b', [Pattern([word('a'), word('a', star), word('b')]), Pattern([word('a', plus), word('b')])]),
        Rule('patterns_optional_b_or_b', [Pattern([word('a', optional), word('b')]), Pattern([Item([]), word('b')])]),
    ]


def unfiltered(registrations: list[Rule]) -> list[GreedyRule]:
    return [GreedyRule(rule.name, rule.patterns, None) for rule in registrations]


def aligned_case(nlp: Language, case_id: str, text: str, doc: Doc, registrations: list[GreedyRule]) -> AlignmentCase:
    matcher = Matcher(nlp.vocab, validate=True)
    for rule in registrations:
        matcher.add(rule.name, [official(pattern) for pattern in rule.patterns], greedy=rule.greedy)
    expected: list[Match] = []
    for key, start, end, alignments in matcher(doc, with_alignments=True):
        if len(alignments) != end - start:
            raise ValueError(f'{case_id}: spaCy returned {len(alignments)} alignments for {end - start} tokens')
        expected.append(AlignedMatch(nlp.vocab.strings[key], start, end, list(alignments)))
    plain = named(nlp, matcher(doc))
    if plain != [Match(found.rule, found.start, found.end) for found in expected]:
        raise ValueError(f'{case_id}: spaCy returns different matches with and without alignments')
    rules: list[Rule] = [*registrations]
    return AlignmentCase(case_id, text, token_records(doc, text), span_records(doc.sents), [], [], rules, expected)


def generate_alignments(nlp: Language) -> Fixture:
    require_pinned_unicode()
    cases: list[Case] = []
    for index, (characters, notation, _) in enumerate(UPSTREAM_NON_GREEDY_ALIGNMENTS):
        words = list(characters)
        cases.append(aligned_case(nlp, f'upstream-non-greedy-{index}', ' '.join(words), noun_document(nlp, words),
                                  [GreedyRule('PATTERN', [upstream_pattern(notation)], None)]))
    for index, (characters, notation, _) in enumerate(UPSTREAM_GREEDY_LONGEST_ALIGNMENTS):
        words = list(characters)
        cases.append(aligned_case(nlp, f'upstream-greedy-longest-{index}', ' '.join(words), noun_document(nlp, words),
                                  [GreedyRule('PATTERN', [upstream_pattern(notation)], Greedy.LONGEST)]))
    # Every sequence of up to three repetition operators, where most merging of paths happens.
    sequences = unfiltered(exhaustive_rules())
    for words in binary_words():
        cases.append(aligned_case(nlp, 'binary-' + (''.join(words) or 'empty'), ' '.join(words), noun_document(nlp, words), sequences))
    branching = unfiltered(branching_rules())
    for words in ALIGNMENT_BRANCHING_WORDS:
        cases.append(aligned_case(nlp, f'branching-{len(words)}-' + ''.join(word[0] for word in words), ' '.join(words),
                                  noun_document(nlp, words), branching))
    # Several rules, FIRST and LONGEST filters, and rules without a filter among them.
    interactions = greedy_interaction_rules()
    for name, words in GREEDY_INTERACTION_WORDS:
        cases.append(aligned_case(nlp, f'rules-{name}', ' '.join(words), noun_document(nlp, words), interactions))
    cases.append(aligned_case(nlp, 'rules-pipeline', GREEDY_PIPELINE_TEXT, nlp(GREEDY_PIPELINE_TEXT), interactions))
    # Annotation, set and negated conditions on pipeline documents, Unicode and the empty text.
    annotated = unfiltered(rules())
    for name, text in ALIGNMENT_PIPELINE_TEXTS:
        cases.append(aligned_case(nlp, f'pipeline-{name}', text, nlp(text), annotated))
    # Ranges beside other items, items that take no tokens, and rules with several patterns.
    ranges = unfiltered(alignment_range_rules())
    for words in binary_words():
        cases.append(aligned_case(nlp, 'ranges-' + (''.join(words) or 'empty'), ' '.join(words), noun_document(nlp, words), ranges))
    source = Path(spacy.__file__).parent / 'matcher' / 'matcher.pyx'
    return Fixture(Versions(spacy.__version__, thinc.__version__), 'en_core_web_md 3.8.0', hashlib.sha256(source.read_bytes()).hexdigest(), cases)


def generate(exhaustive: bool = False, branching: bool = False, lower: bool = False, flags: bool = False,
             length: bool = False, more_flags: bool = False, sets: bool = False, greedy: bool = False,
             alignments: bool = False) -> Fixture:
    if (spacy.__version__, thinc.__version__) != ('3.8.14', '8.3.13'):
        raise ValueError('Use the pinned reference environment')
    nlp = spacy.load('en_core_web_md')
    if nlp.meta['version'] != '3.8.0':
        raise ValueError('Use en_core_web_md 3.8.0')
    if lower:
        return generate_lower(nlp)
    if flags:
        return generate_flags(nlp)
    if length:
        return generate_length(nlp)
    if more_flags:
        return generate_more_flags(nlp)
    if sets:
        return generate_sets(nlp)
    if greedy:
        return generate_greedy(nlp)
    if alignments:
        return generate_alignments(nlp)
    if exhaustive or branching:
        return generate_exhaustive(nlp, branching)
    cases: list[Case] = []
    for case_id, text in [('ordinary', 'Alice saw Bob and Carol.'), ('sentences', 'Alice left. Bob stayed.'), ('unicode', 'Zoë sees 👩🏽‍💻 today.'), ('empty', '')]:
        cases.append(case(nlp, case_id, text, nlp(text)))
    for index, words in enumerate([['a'], ['b'], ['a', 'a', 'a'], ['a', 'a', 'b', 'a', 'b'], ['b', 'a', 'b', 'b', 'a'], ['a', 'b', 'a', 'a']]):
        count = len(words)
        doc = make_doc(nlp.vocab, words=words, spaces=[True] * (count - 1) + [False], heads=[0] * count, deps=['ROOT'] + ['dep'] * (count - 1), pos=['NOUN'] * count, tags=['NN'] * count, lemmas=words, morphs=['Case=Acc,Nom|Number=Sing'] * count)
        cases.append(case(nlp, f'repetition-{index}', ' '.join(words), doc))
    source = Path(spacy.__file__).parent / 'matcher' / 'matcher.pyx'
    return Fixture(Versions(spacy.__version__, thinc.__version__), 'en_core_web_md 3.8.0', hashlib.sha256(source.read_bytes()).hexdigest(), cases)


def write_fixture(output: Path, fixture: Fixture) -> None:
    output.parent.mkdir(parents=True, exist_ok=True)
    with output.open('x', encoding='utf-8') as stream:
        stream.write(json.dumps(asdict(fixture), ensure_ascii=False) + '\n')


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('output', type=Path)
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument('--exhaustive', action='store_true')
    modes.add_argument('--branching', action='store_true')
    modes.add_argument('--lower', action='store_true')
    modes.add_argument('--flags', action='store_true')
    modes.add_argument('--length', action='store_true')
    modes.add_argument('--more-flags', action='store_true')
    modes.add_argument('--sets', action='store_true')
    modes.add_argument('--greedy', action='store_true')
    modes.add_argument('--alignments', action='store_true')
    args = parser.parse_args()
    output: object = args.output
    if not isinstance(output, Path):
        raise TypeError('Output must be a path')
    if output.exists():
        parser.error('Output exists; frozen expectations stay unchanged')
    exhaustive: object = args.exhaustive
    if not isinstance(exhaustive, bool):
        raise TypeError('Exhaustive flag must be boolean')
    branching: object = args.branching
    if not isinstance(branching, bool):
        raise TypeError('Branching flag must be boolean')
    lower_mode: object = args.lower
    if not isinstance(lower_mode, bool):
        raise TypeError('Lower flag must be boolean')
    flag_mode: object = args.flags
    if not isinstance(flag_mode, bool):
        raise TypeError('Flags flag must be boolean')
    length_mode: object = args.length
    if not isinstance(length_mode, bool):
        raise TypeError('Length flag must be boolean')
    more_flag_mode: object = args.more_flags
    if not isinstance(more_flag_mode, bool):
        raise TypeError('More-flags flag must be boolean')
    set_mode: object = args.sets
    if not isinstance(set_mode, bool):
        raise TypeError('Sets flag must be boolean')
    greedy_mode: object = args.greedy
    if not isinstance(greedy_mode, bool):
        raise TypeError('Greedy flag must be boolean')
    alignment_mode: object = args.alignments
    if not isinstance(alignment_mode, bool):
        raise TypeError('Alignments flag must be boolean')
    fixture = generate(exhaustive, branching, lower_mode, flag_mode, length_mode, more_flag_mode, set_mode, greedy_mode, alignment_mode)
    write_fixture(output, fixture)
    print(f'{output}: {len(fixture.cases)} cases, {sum(len(case.tokens) for case in fixture.cases)} tokens, '
          f'{sum(len(case.rules) for case in fixture.cases)} rule registrations, '
          f'{sum(len(case.expected) for case in fixture.cases)} matches')


if __name__ == '__main__':
    main()
