# Scoring rubric

Claude reads this to grade every collected story. Edit it in the app under Settings > Ranking. Saving a change starts a new rubric version, so you can re-grade.

## Reader

A Filipino living in the US. Two segments:
- **Immigrant parents:** Philippine news, remittances, consular and immigration matters, health care work.
- **US-born or US-raised adult children:** identity, culture, food, US politics that touch the community.

Write the score for the first segment; give a small bonus to stories the second would forward.

## Scores

| Field | Range | Meaning |
|---|---|---|
| relevance | 0-5 | How directly it concerns Filipinos in America or the Philippines as they experience it from here. 0 = no Filipino angle. 5 = about the community or directly changes their lives. |
| impact | 0-5 | How much it changes what a reader knows, pays, risks or can do. Policy, money, safety and rights score high; feel-good features score low. |
| novelty | 0-5 | New information versus the last two issues (the sent log is provided). A follow-up with real news can still score 3+. |
| engagement | 0-5 | Predicted open/click/forward appeal for this audience (personal stakes, a "what to do" angle, pride, local hook, emotion, food and culture). A prediction until click data exists. |
| timeliness | 0-5 | 5 = in the last 3 days, 3 = this week, 1 = older than 10 days. Outside the 14-day window = 0. |

`source_tier` (1-4) is taken from sources.yaml, not scored. Unknown outlets are tier 2 at best, and the scorer notes it.

## Showbiz

The Showbiz section is there for engagement, so grade it on its own terms:

- **Relevance:** 3 for news about a well-known Philippine celebrity, film, series or music act. 4 to 5 with a US link (US tour or screening, Fil-Am star, a story the community here is talking about). 2 for minor names, teasers and promos. 0 to 1 for foreign entertainment with no Filipino angle.
- **Impact:** usually 0 to 1. Do not raise it to help the story rank.
- **Engagement:** 4 to 5 only for names or moments most readers would recognize and share.
- Rumors nobody involved has confirmed: engagement 2 at most, and flag `unconfirmed_rumor`.

## Ranking formula

The app asks Claude for relevance, impact and engagement (novelty and timeliness come later, with the sent log). The weights that turn them into the 0-100 score are set under Settings > Ranking.

## Tags

Sections and flags are listed with the instructions above.

- **metros:** any of `la`, `sf_bay`, `san_diego`, `honolulu`, `las_vegas`, `nyc_nj`, `chicago`, `seattle`, `dc`, `texas`, `national`.

## Shortlist rules

- Top 25 by priority inside the window.
- At least 2 per section when available (fact_check: at least 1).
- Group near-duplicates; show the best-tier version and list the others.
- Never more than 3 items from the same outlet in the top 25.
