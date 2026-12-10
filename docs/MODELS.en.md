# Models: direct links and "download a piece"

TorrAi works with any GGUF model. Below are verified direct Hugging Face
links: click to download the whole file — or import the link straight into
TorrAi ("+ Add" → URL) and download just a piece.

## Download a piece — the model still works

Inside TorrAi a model is split into layers. You do not have to download all
of it:

1. Import the model **by URL** and set a space limit **smaller than the full
   size** (for example `0.04` GB instead of the whole file).
2. TorrAi keeps the beginning of the file and marks the release as partial.
3. Switch chat to **distributed** mode: other network participants who
   already have the missing layers will compute them for you. TorrAi will
   also fetch the rest of the file later (DHT/web-seeds/peers).

The piece must contain the start of the file whole — header plus embedding
table (about 32 MB and up for SmolLM2-135M). Honest limitations:

- with no nodes holding the missing layers and no download source, chat
  cannot run — TorrAi shows the reason instead of faking an answer;
- a piece is stored as a sparse file: TorrAi keeps the ranges of the
  header, embedding table, `output`/`output_norm` and the first blocks
  within your limit, with holes elsewhere that nodes/download fill in.
  The limit must fit the mandatory tensors: about 32 MB and up for
  SmolLM2-135M (verified: 48 MB of 105 MB), about 250 MB of 469 MB for
  Qwen2.5-0.5B (verified: 264 MB sparse file + blocks on a node = same text);
- the built-in Python kernel is slow (tokens per second, not llama.cpp
  speed) — enough to try things and on weak machines; for speed plug in
  llama-server/Ollama in settings;
- supported architectures are **llama** and **qwen2** (with q/k/v bias) and
  quants F32/F16/BF16/Q4_0/Q4_1/Q5_0/Q5_1/Q8_0/Q4_K/Q5_K/Q6_K; anything else
  is refused at import with an explanation instead of breaking silently.

## Model catalog

| Model | File size | Direct link | Verification status |
|---|---|---|---|
| **SmolLM2-135M-Instruct** (Q4_K_M) | 101 MiB | [Download from Hugging Face](https://huggingface.co/unsloth/SmolLM2-135M-Instruct-GGUF/resolve/main/SmolLM2-135M-Instruct-Q4_K_M.gguf) | ✅ Fully verified: local, distributed (15 and 30 blocks on a node), a 48 MB piece of 105 MB, token comparison against llama.cpp. Best starting point. |
| **Qwen2.5-0.5B-Instruct** (Q4_K_M) | 469 MiB | [Download from Hugging Face](https://huggingface.co/Qwen/Qwen2.5-0.5B-Instruct-GGUF/resolve/main/qwen2.5-0.5b-instruct-q4_k_m.gguf) | ✅ Local generation is correct ("Paris."), top-1 matched llama.cpp; piece mode works too (264 MB sparse import + blocks on a node); slow on the CPU kernel. |
| **SmolLM2-360M-Instruct** (Q8_0) | 368 MiB | [Download from Hugging Face](https://huggingface.co/HuggingFaceTB/SmolLM2-360M-Instruct-GGUF/resolve/main/smollm2-360m-instruct-q8_0.gguf) | ✅ Verified locally: tokenization and first token ("Paris") matched llama.cpp; piece mode works too (89 MiB sparse of 369 MiB + blocks on a node = same text as local). |
| **Qwen2.5-1.5B-Instruct** (Q4_K_M) | 1.04 GiB | [Download from Hugging Face](https://huggingface.co/Qwen/Qwen2.5-1.5B-Instruct-GGUF/resolve/main/qwen2.5-1.5b-instruct-q4_k_m.gguf) | ✅ Verified locally: top-1 "Paris" matched llama.cpp; piece mode works too (449 MiB sparse of 1066 MiB + blocks on a node = same text); prefill ~2 min on the CPU kernel — patience or llama-server advised. |

## How to import by URL

1. Open TorrAi → "+ Add" → source "URL" → paste a direct link above.
2. Space limit: `0` downloads everything; smaller than the file downloads
   only a piece (the start of the file) — TorrAi fetches the rest from
   nodes or later.
3. Wait for verification ("Ready" / READY status for a complete file).
4. Open chat: for a piece pick **distributed** mode and make sure a node
   with the remaining layers is reachable; a complete file also works
   locally.

Links point at Hugging Face (`resolve/main`) — these are direct GGUF files
that TorrAi downloads itself on URL import.
