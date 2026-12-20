//! WebVTT as returned by the Graph `callTranscript` content endpoint.
//!
//! Text is copied as written. A cue that cannot be read is counted, not repaired.

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Cue {
    pub start_ms: u64,
    pub end_ms: u64,
    pub speaker: Option<String>,
    pub text: String,
}

#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub struct ParsedVtt {
    pub cues: Vec<Cue>,
    pub malformed: usize,
}

pub fn parse(input: &str) -> Option<ParsedVtt> {
    let input = input.trim_start_matches('\u{feff}').replace("\r\n", "\n");
    if !input.starts_with("WEBVTT") {
        return None;
    }
    let mut parsed = ParsedVtt::default();
    for block in input.split("\n\n").skip(1) {
        let lines: Vec<&str> = block.lines().filter(|line| !line.is_empty()).collect();
        let Some(first) = lines.first() else {
            continue;
        };
        if ["NOTE", "STYLE", "REGION"]
            .iter()
            .any(|kind| first.starts_with(kind) && !first.contains("-->"))
        {
            continue;
        }
        let Some(timing) = lines.iter().take(2).position(|line| line.contains("-->")) else {
            parsed.malformed += 1;
            continue;
        };
        let Some((start_ms, end_ms)) = timing_line(lines[timing]) else {
            parsed.malformed += 1;
            continue;
        };
        for (speaker, text) in voice_spans(&lines[timing + 1..].join("\n")) {
            parsed.cues.push(Cue {
                start_ms,
                end_ms,
                speaker,
                text,
            });
        }
    }
    Some(parsed)
}

fn timing_line(line: &str) -> Option<(u64, u64)> {
    let (start, rest) = line.split_once("-->")?;
    let start = offset_ms(start.trim())?;
    let end = offset_ms(rest.split_whitespace().next()?)?;
    (end >= start).then_some((start, end))
}

/// `HH:MM:SS.mmm` or `MM:SS.mmm`. The fold over `:` follows Rusty Teams'
/// `offset_seconds` (MIT, see THIRD_PARTY_NOTICES.md); unlike upstream, an
/// unreadable part is an error and not zero.
fn offset_ms(text: &str) -> Option<u64> {
    let (clock, fraction) = text.split_once('.')?;
    if fraction.len() != 3 || !(2..=3).contains(&clock.split(':').count()) {
        return None;
    }
    let seconds = clock.split(':').try_fold(0u64, |total, part| {
        total.checked_mul(60)?.checked_add(part.parse().ok()?)
    })?;
    seconds
        .checked_mul(1000)?
        .checked_add(fraction.parse().ok()?)
}

fn voice_spans(payload: &str) -> Vec<(Option<String>, String)> {
    let mut spans: Vec<(Option<String>, String)> = Vec::new();
    let mut speaker: Option<String> = None;
    let mut text = String::new();
    let mut rest = payload;
    let mut flush = |speaker: &Option<String>, text: &mut String| {
        let cleaned = decode(text)
            .split_whitespace()
            .collect::<Vec<_>>()
            .join(" ");
        if !cleaned.is_empty() {
            spans.push((speaker.clone(), cleaned));
        }
        text.clear();
    };
    while let Some(open) = rest.find('<') {
        let Some(close) = rest[open..].find('>').map(|at| open + at) else {
            break;
        };
        text.push_str(&rest[..open]);
        let tag = &rest[open + 1..close];
        if tag == "/v" {
            flush(&speaker, &mut text);
            speaker = None;
        } else if tag == "v" || tag.starts_with("v ") || tag.starts_with("v.") {
            flush(&speaker, &mut text);
            speaker = tag
                .split_once(' ')
                .map(|(_, name)| decode(name).trim().to_string())
                .filter(|name| !name.is_empty());
        }
        rest = &rest[close + 1..];
    }
    text.push_str(rest);
    flush(&speaker, &mut text);
    spans
}

fn decode(text: &str) -> String {
    text.replace("&lt;", "<")
        .replace("&gt;", ">")
        .replace("&quot;", "\"")
        .replace("&#39;", "'")
        .replace("&nbsp;", " ")
        .replace("&lrm;", "")
        .replace("&rlm;", "")
        .replace("&amp;", "&")
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn keeps_speakers_times_and_words() {
        let parsed = parse(
            "WEBVTT\r\n\r\nid-1\r\n00:00:01.500 --> 00:00:04.000\r\n<v Dana Lee>What did you own?</v>\r\n\r\n01:02:03.004 --> 01:02:05.000 align:start\r\n<v Priya Shah (Guest)>I owned R&amp;D\r\nretries.</v>\r\n",
        )
        .unwrap();
        assert_eq!(parsed.malformed, 0);
        assert_eq!(parsed.cues[0].speaker.as_deref(), Some("Dana Lee"));
        assert_eq!(
            (parsed.cues[0].start_ms, parsed.cues[0].end_ms),
            (1500, 4000)
        );
        assert_eq!(parsed.cues[1].start_ms, 3_723_004);
        assert_eq!(parsed.cues[1].text, "I owned R&D retries.");
    }

    #[test]
    fn splits_two_voices_in_one_cue_and_leaves_untagged_speech_unnamed() {
        let parsed = parse(
            "WEBVTT\n\n00:01.000 --> 00:02.000\n<v A>One.</v><v B>Two.</v>\n\n00:03.000 --> 00:04.000\nNo tag",
        )
        .unwrap();
        let speakers: Vec<_> = parsed.cues.iter().map(|c| c.speaker.as_deref()).collect();
        assert_eq!(speakers, [Some("A"), Some("B"), None]);
    }

    #[test]
    fn counts_unreadable_cues_and_skips_notes() {
        let parsed = parse(
            "WEBVTT\n\nNOTE hi\n\nxx:01.000 --> 00:02.000\n<v A>lost</v>\n\nstray text\n\n00:05.000 --> 00:04.000\n<v A>backwards</v>",
        )
        .unwrap();
        assert!(parsed.cues.is_empty());
        assert_eq!(parsed.malformed, 3);
        assert!(parse("{\"error\":1}").is_none());
    }
}
