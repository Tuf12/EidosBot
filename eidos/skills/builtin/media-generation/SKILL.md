---
name: media-generation
version: 1.0.0
description: Generate images and short video clips from text prompts with Meta Muse Image (muse-image-2.0) and Muse Video (muse-video-2.0), saved into the workspace and shared with the user.
author: eidos-core
tags: [media, image, video, generation, muse-image, muse-video]
tools_required:
  - generate_image
  - generate_video
  - share_file
---

# Media Generation Procedure

## 1. Objective
Create images and short video clips from natural-language prompts using Meta's Muse Image 2.0 (`muse-image-2.0`) and Muse Video 2.0 (`muse-video-2.0`) on the Model API. Both save into `~/EidosWorkspace/generated/`.

## 2. Operating Principles
- **Images:** Use `generate_image` with a rich prompt (subject, style, lighting, composition). It returns the saved file path(s). Images come back as WebP by default; pass `filename` to name the file, `n` to generate several variants.
- **Video:** Use `generate_video` with a prompt that describes motion and camera movement, not just a still scene. Rendering is asynchronous and usually takes 30-120 seconds — tell the user it is generating, then wait for the tool result. `duration` is whole seconds up to 30 (default 10); `ratio` is one of `16:9`, `9:16`, `1:1`, `4:3`, `3:4`, `21:9`.
- **Delivery:** After generation succeeds, call `share_file` with the returned path so the user can view, open, and download the media in the desktop pill and web app. Mention the file name in your reply.
- **Provider requirement:** Media generation needs the Meta Model API key (`models.meta.api_key` or `MODEL_API_KEY`). Local Ollama and Chutes cannot serve these models. If the tool reports the key is missing, say so plainly and tell the user which config key to set.
- **Retries:** If a video job fails or times out, the error includes the video id; you can offer to retry with a reworded prompt rather than resubmitting blindly. Do not generate duplicates of a clip that already saved successfully.
