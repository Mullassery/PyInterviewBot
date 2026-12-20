//! Usage: teams-check <connection id> [--write] [--invite <email>]

use std::process::ExitCode;
use std::time::Duration;

use teams_adapter::check::{run, Options, Outcome};
use teams_adapter::config::TeamsConfig;

const USAGE: &str = "usage: teams-check <connection id> [--write] [--invite <email>]

Without --write it changes nothing. --write books, moves and removes one meeting
in the organizer's calendar and sends the organizer one email. --invite (with
--write) also sends that address an invitation and a cancellation.";

fn arguments() -> Option<(String, Options)> {
    let mut connection = None;
    let mut options = Options::default();
    let mut args = std::env::args().skip(1);
    while let Some(arg) = args.next() {
        match arg.as_str() {
            "--write" => options.write = true,
            "--invite" => options.invite = Some(args.next().filter(|to| to.contains('@'))?),
            _ if arg.starts_with('-') || connection.is_some() => return None,
            _ => connection = Some(arg),
        }
    }
    (options.write || options.invite.is_none()).then_some(())?;
    Some((connection?, options))
}

async fn check(connection: &str, options: &Options) -> Result<bool, String> {
    let config = TeamsConfig::from_env()?.ok_or("TEAMS_CONNECTIONS is not set")?;
    let checks = run(&config, connection, options, Duration::from_secs(5)).await?;
    let mut passed = true;
    for check in checks {
        match check.outcome {
            Outcome::Passed => println!("ok       {}", check.name),
            Outcome::Skipped(why) => println!("skipped  {} ({why})", check.name),
            Outcome::Failed(why) => {
                passed = false;
                println!("FAILED   {}\n         {why}", check.name);
            }
        }
    }
    Ok(passed)
}

#[tokio::main(flavor = "current_thread")]
async fn main() -> ExitCode {
    let Some((connection, options)) = arguments() else {
        eprintln!("{USAGE}");
        return ExitCode::from(2);
    };
    match check(&connection, &options).await {
        Ok(true) => ExitCode::SUCCESS,
        Ok(false) => ExitCode::FAILURE,
        Err(error) => {
            eprintln!("{error}");
            ExitCode::FAILURE
        }
    }
}
