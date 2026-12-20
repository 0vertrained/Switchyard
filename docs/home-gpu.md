# A model on a GPU of your own (Phase 7)

Switchyard can send requests to a model running on a PC of your own, reached over Tailscale, beside the
cloud providers. This page sets one up: an RTX 3090 (24 GB) on Windows, serving Gemma 4 31B with
llama.cpp, and the gateway on a Mac calling it. ADR 0010 says why llama.cpp and not vLLM.

The PC is a provider like any other. It is priced at what its electricity costs, and it is in no route
until you put it in one: first `evals.sh compare` grades its answers on Ensemble's own prompts beside
the cloud models', and you decide from that.

## What fits on 24 GB

- A 27 to 31B model in 4 bits, entirely on the card: Gemma 4 31B (the model Ensemble uses on Ollama
  Cloud, here in Google's own 4-bit release, 17.7 GB) or Qwen3.8 27B (16 to 18 GB).
- With room left for a 65,536-token context with an 8-bit cache, one request at a time. 99% of
  Ensemble's requests need less than 44,000 tokens, prompt and answer together, and the longest seen
  needed 56,000.
- A much larger mixture-of-experts model fits only with its experts in the PC's own memory
  (`--n-cpu-moe`), which needs 64 GB of RAM or more and is far slower to read long prompts.

Measured on December 20, 2026 with Gemma 4 31B, from the Mac over Tailscale: a 9,243-token Ensemble
prompt read in 8.2 s (1,120 tokens a second), and answers written at 32 to 35 tokens a second. Gemma 4
thinks before it answers by default: one answer of 454 characters came after about 4,900 tokens of
thinking, 157 s in all. The thinking is returned apart from the answer and is not graded.

## On the PC (Windows, PowerShell)

1. **Tailscale.** Sign in with the same account as the Mac. `& "C:\Program Files\Tailscale\tailscale.exe" ip -4`
   prints its address, which starts with `100.`.
2. **Driver.** `nvidia-smi` shows the card and the driver. A driver for CUDA 13.5 (version 621 here)
   needs llama.cpp's CUDA 13.5 build: the CUDA 12.4 build stopped at `CUDA error: out of memory` in
   `cudaStreamCreateWithFlags`, with 23 GB of the card free.
3. **Port and sleep**, in an admin terminal. The rule admits Tailscale's addresses only, not the rest of
   the home network:

   ```powershell
   New-NetFirewallRule -DisplayName "llama-server over Tailscale" -Direction Inbound -Protocol TCP -LocalPort 8090 -RemoteAddress 100.64.0.0/10 -Action Allow
   powercfg /change standby-timeout-ac 0
   ```

4. **llama.cpp**, the newest CUDA 13.5 build from its GitHub releases (the "latest" release has no
   binaries; the numbered builds do):

   ```powershell
   $ProgressPreference = "SilentlyContinue"
   $dir = "$env:USERPROFILE\llama.cpp"; $new = "$dir\cuda13"
   New-Item -ItemType Directory -Force $new | Out-Null
   $releases = Invoke-RestMethod "https://api.github.com/repos/ggml-org/llama.cpp/releases?per_page=10"
   $rel = $releases | Where-Object { $_.assets.name -match "^llama-.*-bin-win-cuda-13\.5-x64\.zip$" } | Select-Object -First 1
   $main = $rel.assets | Where-Object { $_.name -match "^llama-.*-bin-win-cuda-13\.5-x64\.zip$" }
   $cudart = $rel.assets | Where-Object { $_.name -eq "cudart-llama-bin-win-cuda-13.5-x64.zip" }
   Invoke-WebRequest $main.browser_download_url -OutFile "$new\llama.zip"
   Expand-Archive "$new\llama.zip" $new -Force
   $exe = Get-ChildItem $new -Recurse -Filter llama-server.exe | Select-Object -First 1
   Invoke-WebRequest $cudart.browser_download_url -OutFile "$new\cudart.zip"
   Expand-Archive "$new\cudart.zip" $exe.DirectoryName -Force
   & $exe.FullName --list-devices
   ```

5. **A key**, made on the PC and sent to the Mac with Taildrop. It never goes through a chat or a
   repository:

   ```powershell
   $dir = "$env:USERPROFILE\llama.cpp"
   $bytes = New-Object byte[] 32
   [Security.Cryptography.RandomNumberGenerator]::Create().GetBytes($bytes)
   Set-Content "$dir\api-key.txt" (-join ($bytes | ForEach-Object { $_.ToString("x2") })) -NoNewline
   & "C:\Program Files\Tailscale\tailscale.exe" file cp "$dir\api-key.txt" <mac's tailscale name>:
   ```

6. **The server.** It listens on the PC's Tailscale address only, asks for the key, and has neither the
   vision projector nor the chat page loaded. The first start downloads the model:

   ```powershell
   $dir = "$env:USERPROFILE\llama.cpp"
   Set-Content "$dir\start-model.ps1" @'
   $dir = "$env:USERPROFILE\llama.cpp"
   $exe = (Get-ChildItem "$dir\cuda13" -Recurse -Filter llama-server.exe | Select-Object -First 1).FullName
   $ts = & "C:\Program Files\Tailscale\tailscale.exe" ip -4 | Select-Object -First 1
   & $exe -hf google/gemma-4-31B-it-qat-q4_0-gguf -hff gemma-4-31B_q4_0-it.gguf --no-mmproj `
     --alias gemma-4-31b --ctx-size 65536 --parallel 1 --flash-attn on `
     --cache-type-k q8_0 --cache-type-v q8_0 `
     --host $ts --port 8090 --api-key-file "$dir\api-key.txt" --no-webui --metrics @args
   '@
   powershell -ExecutionPolicy Bypass -File "$dir\start-model.ps1"
   ```

   Closing the window stops the model. When the PC is off or asleep, the gateway's breaker leaves it
   alone and a route falls back to its next target.

## On the Mac

- In `.env`: `HOME_GPU_URL=http://<the PC's Tailscale address>:8090/v1` and `HOME_GPU_API_KEY=` the
  key from step 5 (move the Taildrop file in, then delete it from Downloads). The address stays out of
  the config: the provider names the variable (`base_url_env`), and a provider whose address is unset
  fails at once and falls back, without stopping the gateway.
- `config/ensemble.yaml` has the `home-gpu` provider and its price. Rebuild the gateway after a change:
  `docker compose -f compose.yaml -f deploy/mac/compose.mac.yaml up -d --build gateway`.
- Grade it on Ensemble's prompts, one prompt at a time since the PC answers one at a time:

  ```bash
  bash ~/Switchyard/deploy/mac/evals.sh compare ensemble-20261220 --batch --concurrency 1 --models home-gpu/gemma-4-31b
  ```

## What it costs

The price in the config is the PC's electricity, not a provider's rate: 350 W above idle at $0.30 a
kWh, at the speeds above, which is $0.03 per million tokens read and $0.84 per million written. At
those rates a token written on the PC costs about twice what Ollama Cloud charges for the same model
($0.40), since one 3090 writes one answer at a time; reading is cheap. Change the rate to your own.
What the PC adds is capacity no plan caps, answers that never leave your network, and a provider that
an outage elsewhere does not take down, more than a lower price per token.

## Where it stands

On December 20, 2026 it was tried as above, then switched off. It works, and it reads prompts fast,
but on one 3090 it writes one answer at a time at about 35 tokens a second, which is slower than the
cloud, and at the electricity rate above it costs no less a token. Hosted providers serve the same
model for $0.10 to $0.34 per million tokens written, and a PC kept on for it also draws power while
idle. A comparison of its answers on Ensemble's prompts was stopped after 9 of 142.

The gateway keeps the provider: `home-gpu` is in no route, and with the server off its calls fail at
once. It is worth trying again for work that can wait for the PC, such as a batch of evals overnight,
or with a card that serves several requests at once.
