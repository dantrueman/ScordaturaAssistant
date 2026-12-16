import argparse
import math
import re
import sys
from typing import Tuple

from music21 import converter, stream

from .config import load_config
from .render import build_score, write_musicxml


_ALTER_RE = re.compile(r"<alter>([-+]?\d*\.?\d+)</alter>")

# Some engravers (observed in Dorico) notate an explicit string number not
# with the standard MusicXML <technical><string>N</string></technical>
# element, but as a free-form <other-technical smufl="guitarStringN"/>
# glyph. music21's importer only reads <other-technical>'s text content, not
# its `smufl` attribute, so this information is otherwise silently lost.
# Rewrite it into the standard <string> element before parsing so it comes
# through as a normal StringIndication articulation.
_OTHER_TECHNICAL_RE = re.compile(
    r"<other-technical\b([^>]*?)(?:/>|>(.*?)</other-technical>)", re.DOTALL
)
_GUITAR_STRING_SMUFL_RE = re.compile(r'smufl="guitarString(\d+)"')


def _promote_string_indications(xml_text: str) -> Tuple[str, int]:
    """Rewrite <other-technical smufl="guitarStringN".../> markers into
    <string>N</string> so music21 parses them as a StringIndication
    articulation. Returns (rewritten_xml, count_of_promoted_markers)."""
    count = 0

    def repl(m: re.Match) -> str:
        nonlocal count
        attrs = m.group(1) or ""
        gm = _GUITAR_STRING_SMUFL_RE.search(attrs)
        if gm is None:
            return m.group(0)
        count += 1
        return f"<string>{gm.group(1)}</string>"

    return _OTHER_TECHNICAL_RE.sub(repl, xml_text), count


# Dorico writes its Roman-numeral string indications (I, II, III, ...) as
# plain text <direction><words>III</words></direction> elements, not as
# <technical><string>. A direction sits at a point in the measure's timeline
# (the running <duration>/<forward>/<backup> cursor) and applies to the notes
# that start at that point, in any voice. Rewrite each one into a <string>N</string>
# on those notes before parsing, so it flows through the same string-hint path
# as an explicit <string>. Roman numerals count from the highest string
# (I = 1), matching the MusicXML <string> convention.
_ROMAN_STRING = {"I": 1, "II": 2, "III": 3, "IV": 4, "V": 5}
_MEASURE_RE = re.compile(r"<measure\b.*?</measure>", re.DOTALL)
_TIMELINE_RE = re.compile(
    r"<note\b.*?</note>|<backup\b.*?</backup>|<forward\b.*?</forward>"
    r"|<direction\b.*?</direction>",
    re.DOTALL,
)
_DURATION_RE = re.compile(r"<duration>\s*([-+]?\d*\.?\d+)\s*</duration>")
_WORDS_RE = re.compile(r"<words\b[^>]*>(.*?)</words>", re.DOTALL)
_STAFF_RE = re.compile(r"<staff>\s*(\d+)\s*</staff>")


def _add_string_to_note(note_xml: str, number: int) -> str:
    tag = f"<string>{number}</string>"
    if "<string>" in note_xml:
        return note_xml
    if "<technical>" in note_xml:
        return note_xml.replace("<technical>", "<technical>" + tag, 1)
    m = re.search(r"<notations\b[^>]*>", note_xml)
    if m:
        return note_xml[: m.end()] + f"<technical>{tag}</technical>" + note_xml[m.end():]
    return note_xml.replace("</note>", f"<notations><technical>{tag}</technical></notations></note>")


def _promote_roman_numeral_strings(xml_text: str) -> Tuple[str, int]:
    """Rewrite Dorico's Roman-numeral <words> string directions into <string>
    elements on the notes starting at the same time and staff. Returns
    (rewritten_xml, count_of_numerals_applied)."""
    count = 0

    def fix_measure(mm: re.Match) -> str:
        nonlocal count
        measure = mm.group(0)
        cursor = 0.0
        last_start = 0.0
        numerals = []  # (time, staff, string number)
        notes = []     # (start, end, staff, text) for pitched notes
        for tm in _TIMELINE_RE.finditer(measure):
            tok = tm.group(0)
            dm = _DURATION_RE.search(tok)
            dur = float(dm.group(1)) if dm else 0.0
            if tok.startswith("<note"):
                if re.search(r"<chord\s*/>", tok):
                    start = last_start
                else:
                    start = cursor
                    last_start = start
                    if "<grace" not in tok:
                        cursor += dur
                if "<rest" not in tok:
                    sm = _STAFF_RE.search(tok)
                    notes.append((tm.start(), tm.end(), int(sm.group(1)) if sm else 1, start, tok))
            elif tok.startswith("<backup"):
                cursor -= dur
                last_start = cursor
            elif tok.startswith("<forward"):
                cursor += dur
                last_start = cursor
            else:
                words = [w.strip() for w in _WORDS_RE.findall(tok)]
                if len(words) == 1 and words[0] in _ROMAN_STRING:
                    sm = _STAFF_RE.search(tok)
                    numerals.append((cursor, int(sm.group(1)) if sm else 1, _ROMAN_STRING[words[0]]))
        if not numerals:
            return measure
        out = []
        pos = 0
        for s0, e0, staff, start, tok in notes:
            for t, nstaff, number in numerals:
                if nstaff == staff and abs(t - start) < 1e-6:
                    new_tok = _add_string_to_note(tok, number)
                    if new_tok != tok:
                        count += 1
                        tok = new_tok
                    break
            out.append(measure[pos:s0])
            out.append(tok)
            pos = e0
        out.append(measure[pos:])
        return "".join(out)

    return _MEASURE_RE.sub(fix_measure, xml_text), count


# Dorico omits <time> for a score with no time signature (open meter), so
# music21 assumes 4/4. On export it then splits every bar longer than 4/4 at
# the barline, carrying the overflow into the next measure as tied notes in a
# neighbouring voice: voices jumble and later notes land late. Give each bar
# whose real length (from its note/backup/forward durations) differs from the
# meter in effect an explicit, hidden time signature of that length (in
# sixteenths where it divides evenly) so nothing is split.
_TIME_RE = re.compile(
    r"<time\b[^>]*>\s*<beats>\s*(\d+)\s*</beats>\s*<beat-type>\s*(\d+)\s*</beat-type>",
    re.DOTALL,
)
_DIVISIONS_RE = re.compile(r"<divisions>\s*(\d+)\s*</divisions>")
_PART_RE = re.compile(r"<part\b[^>]*>.*?</part>", re.DOTALL)
_MEASURE_OPEN_RE = re.compile(r"<measure\b[^>]*>")


def _measure_length_divisions(measure_xml: str) -> float:
    """The furthest point reached in the measure, in divisions."""
    cursor = 0.0
    furthest = 0.0
    for tm in _TIMELINE_RE.finditer(measure_xml):
        tok = tm.group(0)
        dm = _DURATION_RE.search(tok)
        dur = float(dm.group(1)) if dm else 0.0
        if tok.startswith("<note"):
            if re.search(r"<chord\s*/>", tok) or "<grace" in tok:
                continue
            cursor += dur
        elif tok.startswith("<backup"):
            cursor -= dur
        elif tok.startswith("<forward"):
            cursor += dur
        furthest = max(furthest, cursor)
    return furthest


def _declare_measure_lengths(xml_text: str) -> Tuple[str, int]:
    """Insert a hidden <time> into each measure whose content length differs
    from the meter in effect. Returns (rewritten_xml, count_inserted)."""
    count = 0

    def fix_part(pm: re.Match) -> str:
        nonlocal count
        divisions = None
        meter_quarters = 4.0  # music21's assumption until a <time> is seen
        pieces = []
        pos = 0
        for mm in _MEASURE_RE.finditer(pm.group(0)):
            measure = mm.group(0)
            dm = _DIVISIONS_RE.search(measure)
            if dm:
                divisions = int(dm.group(1))
            tm = _TIME_RE.search(measure)
            if tm:
                meter_quarters = int(tm.group(1)) * 4.0 / int(tm.group(2))
                continue
            open_tag = _MEASURE_OPEN_RE.match(measure).group(0)
            if not divisions or 'implicit="yes"' in open_tag:
                continue
            length = _measure_length_divisions(measure) / divisions  # quarters
            if length <= 0 or abs(length - meter_quarters) < 1e-6:
                continue
            for beat_type in (16, 32, 64):
                beats = length * beat_type / 4.0
                if abs(beats - round(beats)) < 1e-6 and round(beats) > 0:
                    break
            else:
                continue
            tag = (
                '<attributes><time print-object="no"><beats>%d</beats>'
                "<beat-type>%d</beat-type></time></attributes>" % (round(beats), beat_type)
            )
            start = mm.start()
            pieces.append((start + len(open_tag), tag))
            meter_quarters = length
            count += 1
        text = pm.group(0)
        out = []
        last = 0
        for at, tag in pieces:
            out.append(text[last:at])
            out.append(tag)
            last = at
        out.append(text[last:])
        return "".join(out)

    return _PART_RE.sub(fix_part, xml_text), count


def _snap_alter(v: float) -> float:
    """Quarter-tone alters (multiples of 0.5) pass through. A value within
    0.1 of a quarter-tone (e.g. an 11-limit HEJI flag, 0.522) snaps to it; any
    other fractional alter (HEJI commas such as -0.266 or 0.903) snaps to the
    nearest semitone, so a comma never turns into a spurious quarter-tone
    glyph."""
    quarter = round(v * 2) / 2
    return quarter if abs(v - quarter) <= 0.1 else float(round(v))


# Standard (12-EDO) <accidental> names; anything else (quarter-sharp,
# three-quarters-flat, slash-*, arrow/sori/koron forms, ...) is microtonal.
_STANDARD_ACCIDENTALS = {
    "sharp", "flat", "natural", "double-sharp", "sharp-sharp", "flat-flat",
    "natural-sharp", "natural-flat",
}
_ACCIDENTAL_FOR_ALTER = {
    -2: "flat-flat", -1: "flat", 0: "natural", 1: "sharp", 2: "double-sharp",
}
_NOTE_RE = re.compile(r"<note\b.*?</note>", re.DOTALL)
_ACCIDENTAL_RE = re.compile(r"(<accidental\b[^>]*>)([^<]*)(</accidental>)")


def _round_half_up(v: float) -> int:
    """Nearest semitone, exact quarter-tones going up (as MIDI rounding did)."""
    return int(math.floor(v + 0.5))


def _snap_microtonal_alters(xml_text: str, translate_24edo: bool = False) -> Tuple[str, int]:
    """music21's pitch.Accidental only accepts alters in multiples of 0.5
    (natural, sharp, half-sharp, ...). Microtonal systems like HEJI encode
    finer adjustments — e.g. a syntonic comma is ~0.21 semitones — and
    music21 rejects the parse with AccidentalException. Snap every
    out-of-quantum value so the file parses. The finer nuance is lost:
    neither Dorico (which draws no accidental for a bare fractional alter and
    ignores SMuFL glyph names) nor music21 can carry it through.

    With translate_24edo, via _snap_alter (near a quarter-tone -> that
    quarter-tone, else the nearest semitone), leaving quarter-tones alone.
    Without it, every alter is rounded to the nearest 12-EDO semitone and any
    microtonal <accidental> name (quarter-sharp, ...) is rewritten to match,
    so no quarter-tone accidental survives anywhere in the output.
    Returns (rewritten_xml, count_of_changed_values)."""
    count = 0

    if translate_24edo:
        def repl(m: re.Match) -> str:
            nonlocal count
            v = float(m.group(1))
            snapped = _snap_alter(v)
            if snapped != v:
                count += 1
            return f"<alter>{snapped}</alter>"

        return _ALTER_RE.sub(repl, xml_text), count

    def fix_note(nm: re.Match) -> str:
        nonlocal count
        note_xml = nm.group(0)
        new_alter = None

        def alter_repl(m: re.Match) -> str:
            nonlocal count, new_alter
            v = float(m.group(1))
            new_alter = _round_half_up(v)
            if new_alter != v:
                count += 1
            return f"<alter>{new_alter}</alter>"

        note_xml = _ALTER_RE.sub(alter_repl, note_xml, count=1)

        def acc_repl(m: re.Match) -> str:
            name = m.group(2).strip()
            if name in _STANDARD_ACCIDENTALS or new_alter not in _ACCIDENTAL_FOR_ALTER:
                return m.group(0)
            return m.group(1) + _ACCIDENTAL_FOR_ALTER[new_alter] + m.group(3)

        return _ACCIDENTAL_RE.sub(acc_repl, note_xml)

    return _NOTE_RE.sub(fix_note, xml_text), count


def _pick_part(score) -> stream.Part:
    """Pick the first Part. If the input is a Score, take parts[0]; if it's a
    bare Part, return it directly."""
    if isinstance(score, stream.Part):
        return score
    if isinstance(score, stream.Score) and score.parts:
        return score.parts[0]
    parts = list(score.getElementsByClass(stream.Part)) if hasattr(score, "getElementsByClass") else []
    if parts:
        return parts[0]
    raise ValueError("No Part found in the input MusicXML")


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="scordatura")
    parser.add_argument("--input", required=True, help="Input MusicXML path")
    parser.add_argument("--output", required=True, help="Output MusicXML path")
    parser.add_argument("--config", required=True, help="JSON config path")
    parser.add_argument(
        "--translate-24edo",
        action="store_true",
        help="Keep quarter-tone accidentals as quarter-tones (24-EDO). Off by "
        "default: quarter-tones are rounded to semitones, which suits HEJI "
        "scores whose commas would otherwise read as strange 24-EDO music.",
    )
    args = parser.parse_args(argv)

    fb, params, instrument_obj = load_config(args.config)
    with open(args.input, "r", encoding="utf-8") as f:
        xml_text = f.read()
    xml_text, snapped = _snap_microtonal_alters(xml_text, args.translate_24edo)
    if snapped:
        print(
            f"note: snapped {snapped} microtonal <alter> value(s) — "
            f"HEJI commas are not preserved.",
            file=sys.stderr,
        )
    xml_text, promoted = _promote_string_indications(xml_text)
    if promoted:
        print(
            f"note: promoted {promoted} <other-technical smufl=\"guitarStringN\"> "
            f"marker(s) to string indications.",
            file=sys.stderr,
        )
    xml_text, declared = _declare_measure_lengths(xml_text)
    if declared:
        print(
            f"note: declared {declared} bar length(s) the source left implicit "
            f"(hidden time signatures).",
            file=sys.stderr,
        )
    xml_text, roman = _promote_roman_numeral_strings(xml_text)
    if roman:
        print(
            f"note: applied {roman} Roman-numeral string direction(s) as string indications.",
            file=sys.stderr,
        )
    source_score = converter.parse(xml_text, format="musicxml")
    source_part = _pick_part(source_score)

    out_score, warnings = build_score(
        source_part, fb, params=params, instrument_obj=instrument_obj,
        translate_24edo=args.translate_24edo,
    )

    write_musicxml(out_score, args.output)

    print(f"wrote {args.output}")
    if warnings:
        print(f"{len(warnings)} warning(s):", file=sys.stderr)
        for w in warnings:
            print(f"  {w}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
