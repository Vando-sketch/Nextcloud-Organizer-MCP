# 0.2.2 and 1.0.0 compared

`before-after-light.svg` and `before-after-dark.svg` show what the rework of the tools in
1.0.0 changed. Everything in them was measured. This page says how, and has the numbers.

## Eight requests to Claude

Claude Sonnet 5.6 got each request 10 times with each version, 160 runs in all. The
numbers are averages of one run. Tokens are everything Claude read and wrote, including
what came from the prompt cache.

| Request | Tokens 0.2.2 | Tokens 1.0.0 | Calls 0.2.2 | Calls 1.0.0 | Time 0.2.2 | Time 1.0.0 |
|---|--:|--:|--:|--:|--:|--:|
| Which of my tasks are due from 4 to 10 January 2027? List title and due date. | 83,924 | 34,815 | 1 | 1 | 4.1 s | 4.2 s |
| What does my Tuesday, 5 January 2027 look like? Tell me my events and the tasks due that day. | 85,714 | 35,567 | 1 | 1 | 4.1 s | 4.2 s |
| Put these on my Groceries list, one task each: milk, eggs, bread, butter, apples, rice, onions, coffee. | 85,053 | 35,069 | 8 | 1 | 4.6 s | 3.7 s |
| I bought everything on the Groceries list that is tagged 'party'. Tick those off. | 127,401 | 53,241 | 2 | 2 | 5.4 s | 5.2 s |
| Move all tasks tagged 'garden' from my Home list to my Garden list. | 127,829 | 54,522 | 2 | 2 | 5.8 s | 5.8 s |
| Add these to my Private calendar: gym on 11 January 2027 from 18:00 to 19:00, swimming on 12 January from 7:00 to 8:00, piano lesson on 13 January from 17:00 to 17:45, dinner with Kim on 14 January from 19:00 to 21:00, hike on 16 January from 9:00 to 15:00. | 86,040 | 35,562 | 5 | 1 | 5.5 s | 4.7 s |
| The Standup in my Team calendar does not take place on 6, 7 and 8 January 2027. All other dates stay. | 126,240 | 56,310 | 2 | 2 | 4.6 s | 5.1 s |
| In my Team calendar, give every event from 4 to 10 January 2027 that has no reminder yet a reminder 30 minutes before it starts. | 129,815 | 57,308 | 2 | 2 | 6.1 s | 6.0 s |
| **All eight** | **852,017** | **362,394** | **23** | **12** | **40.3 s** | **39.1 s** |

- Correct results: 80 of 80 with 0.2.2, 80 of 80 with 1.0.0. After each run a
  script compared the tasks and events on the server, or the answer, with what was asked.
- **Almost all of the saving is the tool list.** Claude reads it again with every step. It takes
  40,946 tokens in 0.2.2 and 16,463 in 1.0.0.
- **The time hardly changes**, because Claude sends several calls at once and most of the
  time goes into its own answer. Creating several entries at once got 0.8 seconds faster, skipping
  dates 0.5 seconds slower.
- At list prices, the eight requests cost $0.16 with 0.2.2 and $0.11 with 1.0.0. The cost
  falls less than the tokens, because text from the prompt cache is cheap.
- **You save less if your client loads tools only when needed**, as Claude Code does by
  default. The same requests, 5 times each, took 223,220 tokens with 0.2.2 and
  127,527 with 1.0.0 that way, 43% less. All 80 results were correct.

## How it was run

- Claude Code 2.1.316 with `claude -p` and `--model claude-sonnet-5-6`, no other tools and no
  user settings. `ENABLE_TOOL_SEARCH=false` made it load the whole tool list at
  once.
- The system prompt gave the date, 31 December 2026, and said that the user had already
  agreed to what they ask for.
- Each run started on a freshly filled Nextcloud in a container on the same computer: 4 task
  lists with 41 tasks and 2 calendars with 10 events, one of them repeating.
- Both versions took turns on the same Nextcloud.

## The server alone

The same jobs without Claude, middle value of 12 runs. The size is that of the answers, in
characters.

| Job | Time 0.2.2 | Time 1.0.0 | Size 0.2.2 | Size 1.0.0 |
|---|--:|--:|--:|--:|
| Open tasks of all lists | 168 ms | 165 ms | 31,843 | 12,369 |
| Events of one week | 100 ms | 103 ms | 12,312 | 6,162 |
| One day | 226 ms | 234 ms | 5,790 | 2,533 |
| Create 8 tasks | 416 ms | 383 ms | 368 | 964 |
| Complete 5 tasks | 308 ms | 316 ms | 230 | 995 |
