# Third-party notices

## Rusty Teams

- Source: https://github.com/danieldaeschle/rusty-teams
- Version: 0.11.0, commit `96e0d8b6b8d0642866dfaac153aa0a132da899c3`
- Licence: MIT

No Rusty Teams crate is a dependency. Three small pieces were adapted:

| Here | Upstream | Change |
|---|---|---|
| `teams-adapter/src/graph.rs`, `ensure_own_url` | `crates/graph/src/client.rs`, `ensure_graph_url` | Checks against the configured base URL and applies to every request |
| `teams-adapter/src/graph.rs`, `event_body` | `crates/chatsvc/src/calendar/schedule.rs`, `new_event_body` | Rewritten for Graph v1.0 `events`, with `transactionId` |
| `teams-adapter/src/vtt.rs`, `offset_ms` | `crates/chatsvc/src/transcripts.rs`, `offset_seconds` | Milliseconds; an unreadable time is an error instead of zero |

```
MIT License

Copyright (c) 2026 Daniel Däschle

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
```
