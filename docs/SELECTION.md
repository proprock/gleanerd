# Selection design (S10)

Status: accepted on 16 December 2026. Topic routing stays; the option-independent fixes are L116, L118 and S12.

Selection decides whether a story is delivered and to which topic of its
input folder. Today three mechanisms do this, and they overlap. This document
records what the pilot showed, proposes topics defined as sets of named
criteria (option A), describes a smaller alternative (option B) and defines
the comparison that decides between them.

## Behavior during the pilot

L116 and S12 have since changed items 1 and 3: `[interests]` is removed, and
ignore criteria reject a story at selection.

1. **`[interests]`** is a literal filter that runs before topic choice.
   `include` must match, `exclude` rejects, and `exceptions` override an
   exclusion. The local model may recognize a paraphrased exception.
2. **Topics** have a `description` and `keywords`. With an embedding model,
   each story is ranked against its folder's topic descriptions, plus a
   keyword boost and the closest 👍 example. A lead of `topic_margin` decides.
   Otherwise the chat model picks one of the three closest topics or none.
   With `keep_uncertain`, "none" goes to the folder's uncertain topic.
3. **`[criteria]`** are named prompts that a folder, list or source binds as
   `highlight` or `ignore`. The chat model evaluates each publication once,
   before comparison. At the pilot an ignore suppressed the publication only
   when it had no comparison candidate; since L116 a story whose every
   publication is ignored is rejected at selection. A highlight overrides `[interests]` and raises
   priority.

## Pilot evidence (December 2026, 1,527 story selections)

Counts come from the pilot database and are aggregates only.

| Observation | Count | Mechanism |
| --- | --- | --- |
| Decided by embedding lead, no chat call | 937 (61%) | topics |
| Fixed route or missing `require` marker | 435 | routes, unaffected |
| Decided by the chat model | 158 | topics |
| Chat choice whose own reason denies the chosen topic | at least 8 of 158 | topics |
| Kept in an uncertain topic | 18 | topics |
| Rejected or kept by `[interests]` | 0 | interests |
| Stories raised by a highlight | 2 | criteria |
| Publications with an ignore decision | 103 | criteria |
| ...of them accepted anyway | 66 (57 delivered) | criteria (L116) |

The failures have specific causes:

- **Top-three blindness.** The chat model sees only the three topics closest
  by embedding. Its reasons list three topics it rejects ("not politics,
  crime or incidents") even when another topic of the folder fits.
- **Choice before reason.** The topic prompt asks for `topic` before
  `reason`. A small model commits to a key and then explains it, which
  produces a reason such as "unrelated to DIY" next to a DIY topic.
- **Profile confusion.** `[interests]` applies to every folder in English
  literals, while most posts are Russian. Its only rule duplicates a criterion
  and never matched.
- **Half-applied ignore.** An ignore is read before comparison and again only
  on the uncertain route. A publication with any comparison candidate passes
  (fixed by L116).

## Option A: topics as sets of named criteria

`[criteria]` becomes the only vocabulary. A topic lists the criteria that
place a story in it. A folder lists the criteria that drop a story.
`[interests]`, topic `description`, `keywords`, `keyword_weight`,
`topic_margin` and the exception prompt go away.

```toml
[criteria]
open_weight_release = "The news reports a release of language model weights the public can download."
ai_product = "The news is mainly about an AI model, chatbot or AI agent."
os_update = "The news is mainly about an operating system or desktop environment."
commercial_promotion = "The main purpose is a paid placement, sales pitch, promo code or referral offer."

[telegram.folders.news]
ignore = ["commercial_promotion"]

[telegram.folders.news.topics.ai]
criteria = ["open_weight_release", "ai_product"]

[telegram.folders.news.topics.os]
criteria = ["os_update"]
```

**Decision.** The decision is made once per story at selection, after
comparison. One chat request receives the story text and every criterion of
the folder, topic and ignore criteria together. It returns a reason first,
then the matched names. If an ignore criterion matched, the story is
rejected. Otherwise the topic is the one whose criteria matched. When several
topics match, the earlier topic in the folder wins. When none match, the
uncertain topic or rejection applies as today. The decision is cached by
story revision and criteria digest.

**Effects on the failure classes.**

- Top-three blindness: removed, because every topic's criteria are visible.
- Choice before reason: removed, because the reason is written first and
  names are checked against the list.
- Profile confusion: removed, because there is one place to describe a
  topic, written in the posts' language.
- Half-applied ignore: removed, because ignore is part of the story decision
  (this also fixes L116).

**Cost.** Every non-fixed story needs a chat request; today 61% need no
topic request. However, every pilot folder binds an ignore criterion, so
1,588 of the 1,652 processed publications already received a criteria
request. A1 merges that request with topic choice; the per-publication
request before comparison goes away. The prompt grows to every criterion of
the folder, about 10 to 14 short conditions in the pilot.

- **A1:** the chat model only.
- **A2:** embeddings of the criteria texts pre-filter the topics. Only below
  the margin is the chat request sent, still with every criterion of the
  folder.

A2 saves nothing while a folder binds an ignore criterion, because the
request is needed for the ignore decision anyway. It is measured only if A1
is too slow.

**Open points.**

- `highlight` raised two stories in the pilot. A keeps it only if the owner
  wants priority delivery. Otherwise a highlight criterion becomes an ordinary
  topic criterion.
- 👍 examples currently tune embeddings. Under A1 they become labels for
  evaluation and L112, not inputs to the decision.

## Option B: keep embeddings, unify the filters

Topics keep descriptions, keywords and embeddings. `[interests]` is removed.
Ignore criteria are evaluated once per story at selection (fixing L116). The
chat fallback receives all folder topics and writes its reason first. This
changes less configuration but keeps two vocabularies, descriptions and
criteria, and the unexplained embedding decisions.

## Comparison on pilot data

The ticket compares option A with current behavior. Option B is not measured
separately; its two fixes are applied to the baseline.

- **Baseline:** the stored decisions, with ignore applied after comparison,
  so that L116 does not count in A's favor.
- **Candidate:** A1 with the configured local model. Each topic gets one
  criterion drafted literally from its current description, so that the
  mechanism is compared and not new wording. Highlight criteria become
  criteria of the AI topic. Source and folder ignore criteria are unchanged.
- **Sample:** about 150 non-fixed stories, stratified to cover each decision path:
  about 60 embedding-decided, 40 chat-decided, 30 with an ignore decision and
  20 uncertain or rejected.
- **Labels:** 👍 examples where available. Every remaining disagreement
  between baseline and A is labeled by the owner.
- **Metrics:** topic accuracy, ignore precision and recall, uncertain rate,
  chat requests and wall time per story, and reasons that contradict the
  decision.

The script, sample, drafted criteria and labels stay in the Git-ignored
`.local/` directory. Only aggregate results are recorded here.

## Results

The sample held 153 items: 60 embedding-decided, 45 chat-decided, 18
uncertain (every one there was) and 30 with an ignore decision. A1 made 153
requests without errors, 6.6 s on average and 27 s at most, with 10 to 14
criteria each. A pilot criteria request took about 1.3 s.

A1 agreed with the baseline on 72 items. The owner labeled all 81
disagreements. A label naming a missing topic or a topic of another folder
counts as the folder's uncertain topic. Agreements were not labeled, so
overall accuracy is an upper bound.

| Stratum | Disagreements | Baseline right | A1 right | Both wrong |
| --- | --- | --- | --- | --- |
| Embedding-decided | 31 | 9 | 17 | 8 |
| Chat-decided | 32 | 24 | 9 | 1 |
| Uncertain | 1 | 0 | 1 | 0 |
| Ignore decision | 17 | 8 | 6 | 4 |
| **Total** | **81** | **41** | **33** | **13** |

Six labels accepted both decisions. The strata are not proportional to
volume, so accuracy is computed per stratum (agreements plus correct
disagreements) and weighted by the stratum's pool in the pilot: 900
embedding-decided, 133 chat-decided, 18 uncertain and 85 ignore items.

| Stratum | Pool | Baseline | A1 |
| --- | --- | --- | --- |
| Embedding-decided | 900 | 37/60 (62%) | 45/60 (75%) |
| Chat-decided | 133 | 37/45 (82%) | 22/45 (49%) |
| Uncertain | 18 | 17/18 | 18/18 |
| Ignore decision | 85 | 21/30 (70%) | 19/30 (63%) |
| **Weighted by volume** | 1,136 | **about 65%** | **about 72%** |

At pilot volume A1 beats the current pipeline, because the embedding-only
path is the weakest: wrong about a third of the time on about 60% of the
stream. Head to head, the current chat fallback beats A1 (82% against 49%).

- **A1 abstains too often.** No criterion matched 66 of 153 items, and they
  went to the uncertain topic. In the chat-decided stratum this lost 28
  stories that the baseline had placed correctly in most cases. A
  description turned into "mainly about" is a stricter test than choosing
  the closest topic.
- **The embedding lead is the main defect.** In the embedding stratum, A1's
  chat request was right in 17 of 31 disagreements and the embedding lead
  in 9. Most baseline errors were a general topic, usually the
  front-line topic, chosen for news the owner placed in a neighboring topic
  such as weapons and armies.
- **Ignore criteria miss and over-match.** A1 dropped about half of the baseline's
  ignore decisions when ignore criteria shared the request with topic
  criteria. The baseline ignored four weapons and army stories as routine
  front reports. Both missed fundraising appeals and calls to subscribe,
  which the owner counts as promotion.
- **Missing topics are rare.** Eleven labels named a missing topic: humor in
  the politics folder four times, travel and goods twice each, games, crime
  and study once each. All except humor are assigned to the uncertain topic
  directly. Humor in the politics folder needs a trial replay before a topic
  is added.

## Option B check

The current topic request, with every folder topic and the reason before the
topic, ran on the 60 embedding-decided items: 5.4 s per request on average,
13 s at most, no errors. It never answered "none". It changed seven
answers on which the embedding lead and A1 had agreed; the owner labeled
them. The earlier decision was right in four of them, B in one, and both
were acceptable in two. Two items whose answer is ignore are left out
because B decides ignore separately.

| Embedding-decided items (58) | Right |
| --- | --- |
| Embedding lead (current) | 37 (64%) |
| B: chat request with every topic | 39 (67%) |
| A1: criteria request | 45 (78%) |

Most of B's 19 errors force a neighboring topic where the owner chose the
uncertain topic or a daily-life topic. The owner called several labels in
this set close or equivalent, so differences of two or three items are
within labeling noise.

With the chat-decided stratum unchanged, B would reach about 68% weighted
by volume, against about 65% now and about 72% for A1. Sending every story
to the chat model costs about 125 extra requests a day in the pilot, about
11 minutes of inference, for about three points.

## Recommendation

No selection mechanism clearly wins at the pilot's labeling precision.
Option A is about seven points better by volume but five times slower per
request, abstains on 66 of 153 items, dilutes ignore criteria and loses to
the current chat fallback head to head. Option B gains about three points
for 125 extra requests a day and never chooses the uncertain topic. Neither
justifies replacing topic routing now.

Adopt the changes the comparison supports regardless of the option:

1. Apply ignore criteria to a story after comparison (L116), in their own
   request so that topic criteria do not dilute them.
2. Remove `[interests]`; it decided nothing in the pilot.
3. Revise criterion wording (L118).
4. Ask for the reason before the topic in the existing chat request.

A further trial may combine A's semantic check with B's closed choice: every
topic of the folder plus an explicit "uncertain" answer. It should run on
labels collected through the L117 questionnaire, after hard items are left
out.

The owner accepted this recommendation. L116 applied item 1 and S12 items 2
and 4; L118 covers item 3.
