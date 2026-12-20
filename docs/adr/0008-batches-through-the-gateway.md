# 8. Batches go through the gateway, and reserve their worst case

Status: accepted, December 2026

## Context

Judging is most of what an eval costs: grading 142 of Ensemble's answers took $5.37 with Sonnet 5.5 and
$10.59 with Opus 5.5, mostly the 15,000-token prompts that carry each answer. Anthropic's Message Batches
API charges half for every token, in and out, in exchange for answers within hours (most batches end
within the hour, and any request not done in 24 hours expires unbilled). Nobody waits on a judge, so the
trade is a good one.

Two things stood in the way. ADR 0007 says every eval call goes through the gateway, so that eval spend is
in the ledger, under the eval key's budget. And a budget checked per request, as the gateway's is, does not
fit a batch: a batch commits to hundreds of calls at once, and its cost is only known when it ends.

## Decision

- The gateway takes batches: `POST /v1/batches` sends one, `GET /v1/batches/{id}` reports on it and, once it
  has ended, returns every result, and `DELETE /v1/batches/{id}` deletes it at the provider. A batch goes
  to one model with a batch API (Anthropic's, for now) and never falls back.
- A batch passes the same checks as a chat request, in the same order: key, size, model, price, allowlist,
  rate limit (the batch counts as one request), budget.
- The budget check uses the batch's worst case: every prompt at one token per two and a half characters,
  every answer as long as its `max_tokens` allows, at batch prices. It must fit in what is left of the
  key's day, and under `max_cost_usd` when the caller sets one. Ensemble's code-heavy judge prompts run
  about 2.9 characters a token, so the prompt estimate stays on the high side of the bill. The worst case
  stays reserved against the key's budget, for chat requests too, until the batch's real cost replaces it.
- The gateway keeps no prompt or answer text for a batch, only each request's caller id and prompt hash.
  It reads the results from the provider again on each `GET`.
- Each result is written to the ledger and the Parquet request log exactly once, as a request of its own
  carrying the batch's id, at batch prices, on the day it is counted. A database update that only one
  replica can win decides which call counts it. Every replica also checks open batches every five minutes,
  so a batch's cost is counted even if its caller never comes back.
- A caller can name a batch with an idempotency key, so that a retried submission gets back the batch
  already sent instead of paying for it twice. A batch the gateway cannot record is cancelled at once.
- The eval engine sends a run's judgments with `--batch`: one activity sends them, skipping judgments kept
  from an earlier try, and the workflow checks on each batch on a timer until it ends. A second activity
  then writes the judgments to the run's folder and deletes the batch. The batch's idempotency key is tied
  to the workflow execution, so a retried activity finds its batches again, while a later rerun of the run
  sends new ones for whatever is still unjudged.

## Consequences

- Judging costs half. A 142-answer panel by Sonnet and Opus that cost about $16 one call at a time should
  cost about $8 in batches.
- The reservation is about twice the likely cost, because judgments are rarely as long as they may be (the
  judge allows 4,096 tokens; its answers have averaged about 700). For the 142-answer suite it is $5.33
  for Sonnet 5.5 and $10.65 for Opus 5.5, against about $2.60 and $5.13 likely. A batch that would fit
  the budget on its likely cost can be refused on its worst case. That is the point: a budget is a promise
  about the most a key can spend, and batches keep it. The cap and the daily budget have to be set with
  the worst case in mind.
- Latency metrics leave batched requests out, since hours in a provider's queue would swamp them; they are
  still counted in requests, tokens and cost. In the ledger and the request log they carry `batch_id`.
- Anthropic keeps a batch's prompts and results for up to 29 days unless the batch is deleted, and batches
  are not eligible for zero data retention. The eval engine deletes each batch as soon as its judgments are
  saved. Content samples are never kept for batched requests.
- Batches have no fallback. If Anthropic is down, the batch is refused and the run says so; it can be run
  again later, or without `--batch`.
