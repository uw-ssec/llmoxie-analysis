# Cohort comparison

`cohort_comparison.ipynb` compares how two groups use coding agents through the
LLMoxie gateway: SSEC research software engineers and graduate students. It
reads the LiteLLM spend logs and looks for differences in how each group works
with an agent, not in how much they spend.

## Goals

- Describe how each cohort works: which agents and models they use, how they
  prompt, how much the agent does per prompt, which tools it calls, and when
  they work.
- Separate differences between the cohorts from differences between individuals,
  so that one heavy user is not read as a cohort trait.
- Find traffic that is not interactive coding (batch or benchmark runs) and show
  how much it moves the results.

The output is a set of leads to follow up on. It is not a test of a hypothesis.

## Approach

**Data.** Successful requests from the two cohorts, April through June 2026, the
months in which both were active. `cohort_features.py` reduces each request to
counts, lengths, flags and closed vocabularies (agent, model, tool category).
The notebook works from that reduced table, cached as Parquet.

**The unit is a person.** Requests from one person are not independent, so
pooling them would let the busiest person decide the result. Every measure is
computed per person first, and a cohort is summarized by the mean or median of
its people. Engineer keys are merged by LiteLLM user where a user id exists. A
key with no user id counts as one person. Each student holds one key.

**Descriptive only.** With a handful of active people per cohort, a significance
test would not mean much. The plots show every person as their own mark. A
difference is worth believing when most people of one cohort sit apart from most
of the other.

**Human turns.** A request counts as a typed prompt when its last non-system
message is a user message with text the person wrote. Text the client writes
into that slot (injected context, skill bodies, side-call instructions) is
skipped, and so are long prompts that repeat across keys or many times. Dividing
tool calls by typed prompts gives the autonomy measure.

**Word clouds.** The text of the typed prompts is written to one file per
person under `notebooks/.data/`. A word's weight in a cohort is the median over
its people of the word's share of that person's words, so each person counts
once however much they typed and one person cannot set the weight. A word is drawn only when at least two people of
the cohort typed it. A second pair of clouds subtracts, for each word, the
smaller of the two cohort weights, which leaves what one cohort uses more than
the other.

**Scripted traffic.** A person's day is flagged when it has many requests with
sub-second gaps between them. `EXCLUDE_SCRIPTED` drops those days so the results
can be compared with and without them.

## Limits

- Small cohorts. Medians over four or five people move when one person changes.
- Several engineer keys have no user id, so one engineer with two such keys
  shows up as two people.
- Stored prompts are truncated by the gateway, so long prompt lengths are
  estimates.
- Session ids exist for only part of the traffic.

## Running it

The notebook needs the spend-log database on localhost (`LITELLM_DB_URL`
overrides the default connection string).

```bash
pixi run -e notebooks jupyter lab notebooks/cohort_comparison.ipynb
pixi run -e notebooks pytest notebooks
```

Settings are in the first code cell. Set `REBUILD_CACHE = True` after changing
`cohort_features.py`.

## Privacy

The feature table holds no prompt text, tool arguments, key hashes or user ids,
and people appear as labels such as "Engineer 3". The cache directory is
gitignored and must stay out of the repository.

The word clouds are the exception. `notebooks/.data/` holds raw prompt text,
one file per person. It is gitignored and must stay out of the repository, and
the files should not be opened or printed. The rendered clouds show words from
prompts, so check them before sharing the notebook with its outputs.
