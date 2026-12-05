# Release gate: {task}

Nothing goes live before every row is pass or n/a. The guard denies a toggle or A/B start while a row is open.

## Toggle

(fill) The toggle name or A/B id this gate covers, in backticks. The guard matches it. With no toggle: "None, because ...".

## Release checks

Status: todo / pass / n/a. Proof: a link, a screenshot file, or the command and its output.

| # | Check | Status | Proof |
|---|---|---|---|
| 1 | Toggle name known; toggle off = today's behavior | todo | |
| 2 | Toggle or A/B audience = the PM's written ask (link) | todo | |
| 3 | Exposure and strategy read live in the tool | todo | |
| 4 | The feature shows on the PM's own test site | todo | |
| 5 | Every "yes" row of the Places table passed in QA-MATRIX.md | todo | |
| 6 | QA report with screenshots sent to the user | todo | |
| 7 | New text keys sent to localization (date + link) on the day they were made | todo | |
| 8 | Translations done in ALL languages, not EN only (checked on a non-EN site) | todo | |
| 9 | BI events fire live (event id + query result) | todo | |
| 10 | Work built and checked in a preview build (preview link) | todo | |
| 11 | Designer's written OK on the after pictures (link) | todo | |

## Day 1-2 check

(fill) Which number shows the release works, where you read it (dashboard, query), and which day. The result goes to the PM before the PM asks.
