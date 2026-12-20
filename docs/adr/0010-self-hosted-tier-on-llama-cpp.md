# 10. The self-hosted tier runs on llama.cpp, on one 24 GB card

Status: accepted, December 2026

## Context

Phase 7 adds a model on a GPU of your own beside the cloud providers. The roadmap named vLLM for it. The
first such machine is a Windows PC with one RTX 3090 (24 GB), reached over Tailscale.

vLLM is at its best when a whole model fits on the GPUs and many requests run at once: it batches them
continuously and keeps the card busy. It runs on Linux, so on Windows it needs WSL2 or Docker, and a
server inside WSL2 needs its own port forwarding before Tailscale can reach it. It can spill weights to
system memory, but slowly.

On one 24 GB card the models worth running are 27 to 31B models compressed to 4 bits, or larger
mixture-of-experts models whose experts live in the PC's memory. llama.cpp is built for both: it reads
the GGUF files most 4-bit releases ship in (Google's own 4-bit Gemma 4 among them), keeps experts in
system memory with one setting (`--n-cpu-moe`), and has native Windows builds with CUDA. Its server
speaks the OpenAI API, takes an API key and listens on a chosen address.

## Decision

- The self-hosted tier runs llama.cpp's server, natively on Windows, with CUDA. vLLM remains the choice
  for a Linux machine whose GPUs hold the whole model and serve many requests at once.
- The server listens on the PC's Tailscale address only, a firewall rule admits Tailscale's addresses
  only, and every request needs a key. The key is made on the PC and moved to the gateway's machine over
  Tailscale; it is never written into a chat or a repository.
- The gateway reaches it as an OpenAI-style provider whose address comes from an environment variable
  (`base_url_env`), so a private address stays out of the config, which is public. An unset address
  becomes one that cannot resolve: calls fail at once and fall back, and the gateway still starts.
- It is priced at its electricity cost, so the ledger and the budgets count it honestly, and capped at
  32,000 tokens an answer (`max_output_tokens`, which now applies to OpenAI-style providers too), so a
  runaway answer cannot hold the GPU for half an hour.
- It joins no route until `evals.sh compare` has graded its answers on Ensemble's prompts beside the
  cloud models'.

## Consequences

- One request at a time: a second waits for the first, so the provider has long timeouts and no retries,
  and the comparison asks it one prompt at a time.
- Per token written it is not cheaper than a hosted model of the same size at these electricity rates;
  its value is capacity no plan caps, data that stays at home, and independence from a provider's outage.
- Serving many requests at once on this tier, or a second GPU, would call for this decision again.
