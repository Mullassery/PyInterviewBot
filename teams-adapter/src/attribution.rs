//! Who said what.
//!
//! A role is assigned only on a positive match. Nobody becomes the candidate by
//! elimination: an unmatched speaker stays `Unknown` and is never scored.

use interview_domain::meeting::{AttributionBasis, AttributionConfidence, SpeakerRole};

use crate::graph::AttendanceRecord;

#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub struct Person {
    pub name: Option<String>,
    pub email: String,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct Attribution {
    pub role: SpeakerRole,
    pub basis: AttributionBasis,
    pub confidence: AttributionConfidence,
}

impl Attribution {
    fn unknown(basis: AttributionBasis) -> Self {
        Self {
            role: SpeakerRole::Unknown,
            basis,
            confidence: AttributionConfidence::None,
        }
    }
}

pub struct Attributor<'a> {
    pub candidate: &'a Person,
    pub interviewers: &'a [Person],
    pub roster: &'a [AttendanceRecord],
}

/// Lowercase, single spaces, without the suffix Teams adds for outside users.
pub fn normalize_name(name: &str) -> String {
    let mut name = name.trim();
    while let Some(open) = name.rfind('(').filter(|_| name.ends_with(')')) {
        let inner = name[open + 1..name.len() - 1].to_lowercase();
        if !["guest", "external", "unverified"].contains(&inner.as_str()) {
            break;
        }
        name = name[..open].trim_end();
    }
    name.split_whitespace()
        .collect::<Vec<_>>()
        .join(" ")
        .to_lowercase()
}

impl Attributor<'_> {
    pub fn attribute(&self, label: Option<&str>) -> Attribution {
        let Some(label) = label.map(normalize_name).filter(|name| !name.is_empty()) else {
            return Attribution::unknown(AttributionBasis::NoSpeakerLabel);
        };
        let attendees: Vec<&AttendanceRecord> = self
            .roster
            .iter()
            .filter(|record| normalize_name(&record.name) == label)
            .collect();
        if attendees.len() > 1 {
            let same_account = attendees.windows(2).all(|pair| {
                matches!((&pair[0].email, &pair[1].email), (Some(a), Some(b)) if a.eq_ignore_ascii_case(b))
            });
            if !same_account {
                return Attribution::unknown(AttributionBasis::AmbiguousName);
            }
        }
        if let Some(email) = attendees.first().and_then(|record| record.email.as_deref()) {
            let role = if email.eq_ignore_ascii_case(&self.candidate.email) {
                SpeakerRole::Candidate
            } else if self
                .interviewers
                .iter()
                .any(|person| email.eq_ignore_ascii_case(&person.email))
            {
                SpeakerRole::Interviewer
            } else {
                // A signed-in account we do not expect outranks its name.
                return Attribution::unknown(AttributionBasis::NoMatch);
            };
            return Attribution {
                role,
                basis: AttributionBasis::AttendanceEmail,
                confidence: AttributionConfidence::High,
            };
        }
        let named = |person: &Person| {
            person
                .name
                .as_deref()
                .is_some_and(|name| normalize_name(name) == label)
        };
        let is_candidate = named(self.candidate);
        let is_interviewer = self.interviewers.iter().any(named);
        let role = match (is_candidate, is_interviewer) {
            (true, true) => return Attribution::unknown(AttributionBasis::AmbiguousName),
            (true, false) => SpeakerRole::Candidate,
            (false, true) => SpeakerRole::Interviewer,
            (false, false) => return Attribution::unknown(AttributionBasis::NoMatch),
        };
        Attribution {
            role,
            basis: AttributionBasis::DisplayName,
            confidence: AttributionConfidence::Medium,
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn person(name: &str, email: &str) -> Person {
        Person {
            name: Some(name.into()),
            email: email.into(),
        }
    }

    fn attendee(name: &str, email: Option<&str>) -> AttendanceRecord {
        AttendanceRecord {
            name: name.into(),
            email: email.map(str::to_string),
            role: None,
            intervals: vec![],
        }
    }

    fn check(roster: &[AttendanceRecord], label: Option<&str>) -> Attribution {
        Attributor {
            candidate: &person("Priya Shah", "priya@example.com"),
            interviewers: &[person("Dana Lee", "dana@contoso.com")],
            roster,
        }
        .attribute(label)
    }

    #[test]
    fn signed_in_email_is_the_strongest_match() {
        let roster = [
            attendee("P. Shah", Some("Priya@example.com")),
            attendee("Dana Lee", Some("dana@contoso.com")),
        ];
        let candidate = check(&roster, Some("P. Shah"));
        assert_eq!(candidate.role, SpeakerRole::Candidate);
        assert_eq!(candidate.confidence, AttributionConfidence::High);
        assert_eq!(
            check(&roster, Some("Dana Lee")).role,
            SpeakerRole::Interviewer
        );
    }

    #[test]
    fn guest_suffix_is_ignored_but_name_only_matches_stay_medium() {
        let found = check(&[], Some("Priya  Shah (Guest)"));
        assert_eq!(found.role, SpeakerRole::Candidate);
        assert_eq!(found.confidence, AttributionConfidence::Medium);
    }

    #[test]
    fn uncertain_speakers_are_never_guessed() {
        let twins = [attendee("Priya Shah", None), attendee("Priya Shah", None)];
        assert_eq!(
            check(&twins, Some("Priya Shah")).basis,
            AttributionBasis::AmbiguousName
        );
        let impostor = [attendee("Priya Shah", Some("other@example.com"))];
        assert_eq!(
            check(&impostor, Some("Priya Shah")).role,
            SpeakerRole::Unknown
        );
        assert_eq!(check(&[], Some("Sam")).role, SpeakerRole::Unknown);
        assert_eq!(check(&[], None).basis, AttributionBasis::NoSpeakerLabel);
    }
}
