# Commentary Shorts: a faceless gaming channel

Status: approved 2026-11-18; amended 2026-11-19 (game focus with a trending-streamer scan,
pinned streamers, research notes on timings, licences, music and quality gates); amended
2026-11-20 (face zoom and SFX density) and 2026-11-24 (approval is the only manual step,
Twitch-only go-live, virality bar, scoring, clips first, editing look, render sidecar and AI
flag, selector, render spike, always-on gaps, posting for commentary accounts, build order)
and 2026-11-26 (script length, rotation rule, voice speed; settled in CLP-146).
Epic: [CLP-142](https://linear.app/tengdev/issue/CLP-142). Each story below is its own PR
into `dev`.

## Problem

The owner wants a faceless YouTube Shorts channel that posts up to three Shorts a day about
globally known streamers playing trending games. The existing pipeline clips one creator's
long video into reposts. YouTube's monetization rules do not pay for that format:

- Clips and compilations of other people's streams fall under the reused-content policy.
  Permission or a licence does not change that; substantial commentary or editing does.
- The inauthentic-content policy (renamed from "repetitious content" in July 2025 and
  reorganised in July 2026) targets templated, mass-produced uploads. AI narration alone is
  not banned. An AI persona of a real person on a sensitive topic is.
- The Shorts originality update of 2026-10-01 demotes Shorts that show other people's clips
  with nothing of the channel's own.
- Mass re-uploads can also count as spam under the Community Guidelines, which brings strikes.

So the channel posts **clips with original commentary**: the streamer's clip fills most of
the Short, and our own commentary (spoken lines or caption callouts) lands every few seconds
on top of it. Clips on campaign accounts (CLP-90) are unchanged and stay on their own
accounts; a hybrid phase comes after this epic.

Sources for the policy summary are third-party explainers, checked on 2026-11-18. The owner
re-reads YouTube's Help Center monetization policies before applying for the Partner Program.

## Owner decisions

| Question | Decision |
|---|---|
| Revenue | Original commentary first, aiming at the YouTube Partner Program. Hybrid with paid clipping programs later. (2026-11-18) |
| Voice | Free local TTS on the worker. No paid TTS account. (2026-11-18) |
| Discovery | Game focus with an automatic scan (2026-11-19). Each channel names the games it covers, the first being Grand Theft Auto VI, and discovery finds that game's trending and viral streamers on Twitch every day. The owner still curates: pinned streamers are always scanned and their viral clips rank above all others (see "Settled during the 2026-11-24 review"), and excluded streamers are never used. Kai Cenat is the first Twitch pin. Not open trending across all games. |
| Sources at go-live | Twitch only ([CLP-144](https://linear.app/tengdev/issue/CLP-144)). YouTube live and pinned YouTube streamers ([CLP-152](https://linear.app/tengdev/issue/CLP-152)) and Kick ([CLP-153](https://linear.app/tengdev/issue/CLP-153)) come after go-live, not before. (2026-11-24) |
| Virality bar | A clip is a candidate only with at least 10,000 views, or a high views-per-hour rate (see "Candidate filters"). On a day when nothing qualifies, the channel makes no Short. That is a normal outcome, not an alert. (2026-11-24) |
| Approval | **Approval is the only manual step** (2026-11-24). Everything else runs on its own: discovery, fetch and transcribe, script (with the SEO rules for title, description and hashtags), Kokoro voice, Remotion render, custom thumbnail, slot pick on approve, upload with `publishAt`, `thumbnails.set`, and insights tags at approval. The rules that stay: no auto-approve; at most 3 Shorts a day per channel, at least 2 h apart; one-tap approve; one Discord ping when Shorts are ready. No approval, no post. |
| Audience | US Gen Z, English, times in `America/New_York` (the CLP-90 audience). |

## Decisions

| Area | Decision | Why |
|---|---|---|
| Where it runs | Inside the existing worker as a new job kind, `commentary`. No new service. Rendering may move to a render worker on the Mac host if the phase 1 render spike fails (see "Phase 1 render spike"). | Reuses the job queue, leases, budgets, local Whisper, yt-dlp, Remotion, the review app, the scheduler, the YouTube publisher and Discord alerts. |
| The daily job | The monitor creates one job per commentary account per local day at `run_at` (default 06:00 local) with `platform = 'commentary'`, `item_id = '<account_id>:<YYYY-MM-DD>'`, `creator = <account_id>` (`src/clipper/commentary/daily.py`). `jobs` is unique on `(platform, item_id)`, so a restart never makes a second job for the same day. | Discovery, fetching and scripting run as stages of that job, so they get the worker's retries, leases and crash-resume for free. |
| Stage chain | `detected` → `discovering` → `fetching_sources` → `transcribing` → `scripting` → `voicing` → `rendering` → `clips_ready`. The worker picks the stage function by job kind and status; clip jobs keep their chain unchanged. Until a stage's story ships, its placeholder in `src/clipper/pipeline/commentary.py` ends the day's job as `skipped`. | `transcribing` and `rendering` can share code with the clip pipeline; the new statuses keep the commentary steps visible on the status page. |
| Discovery source | Twitch Helix with the existing app access token (`TWITCH_CLIENT_ID`, `TWITCH_CLIENT_SECRET`), for clips made in the last 24 h: **Get Clips** with each of the channel's games' `game_id` (`first = 100`, up to 5 pages, "descending order by view count" per the Helix reference), **Get Clips** with each pinned Twitch streamer's `broadcaster_id` (`first = 20`), **Get Top Games** `first = 20` for the trending boost, and **Get Channel Information** for each streamer's `content_classification_labels`. A pinned streamer's clips count only when the clip's game is one of the channel's `games`: pinning boosts a streamer, it does not widen the game focus. `clipper resolve` fills in each game's `game_id` and each pinned Twitch streamer's `user_id`. | Free, no quota units, clips are already short moments. Scanning by game finds streamers nobody listed. YouTube `search.list` stays unused (100 units a call). |
| Trending streamers | Discovery groups the scanned Twitch clips by streamer and ranks the streamers by view velocity: the sum, over their usable clips, of `view_count / max(age_hours, 1)`, where `age_hours` is the time since the clip was made. A usable clip passes the hard filters of "Candidate filters": one of the channel's games, `language` `en`, at least 5 s, a channel without the `SexualThemes` or `Gambling` label, a game outside the gambling categories and `excluded_game_ids`, and a streamer not in `exclude_streamers`. The virality bar, the score floor and an earlier use do not change the ranking (owner, 2026-11-26). This rule supersedes the wording of the `streamer_rankings` comment in migration `0011`, which is not edited. The top `max_streamers_scanned` (default 50) streamers, plus every pinned streamer, are the day's trending streamers; only their clips become candidates. A streamer in `exclude_streamers` is dropped before ranking, even when trending: the exclude list always wins. The day's ranking is stored in `streamer_rankings` and shown on the review page. | Surfaces the streamers who are blowing up today, not only the biggest names. The owner sees why a streamer was picked, and pins or excludes them. |
| Pinned YouTube streamers | After go-live. A pinned streamer on YouTube (for example IShowSpeed, who streams on YouTube, not Twitch) is scanned by [CLP-152](https://linear.app/tengdev/issue/CLP-152). It reuses the existing YouTube source (the channel's RSS feed and yt-dlp metadata; no `search.list`), keeps the videos of the last 24 h whose title or description names one of the channel's games or their `aliases` (such as "GTA 6"), takes the "most replayed" heatmap peaks as moments, and cuts clips with the existing section download. The on-screen credit is "Clip: youtube.com/@&lt;handle&gt;". Until CLP-152 ships, YouTube pins are listed but not scanned. | Lets the owner include streamers who are not on Twitch, without delaying go-live. |
| Kick | After go-live: [CLP-153](https://linear.app/tengdev/issue/CLP-153) adds Kick discovery. | Not needed for go-live. |
| Candidate filters | A clip is a candidate only when it passes the **virality bar**: `view_count ≥ min_clip_views` (default 10,000) **or** views per hour `≥ min_views_per_hour` (default 400), where views per hour is `view_count / max(age_hours, 1)`. The default 400 is 10,000 views over the 24 h scan window (about 417 an hour), rounded down: a clip on pace to pass 10,000 views within its first day qualifies before it gets there. Discovery also skips a clip that: was used in an earlier commentary Short (any account); is shorter than 5 s; is not of one of the channel's games; has `language` other than `en`; comes from a streamer in `exclude_streamers`; comes from a channel whose classification labels include `SexualThemes` or `Gambling`, or whose `game_id` is in `excluded_game_ids` (gambling categories such as Slots by default). | Only clips that are already proven or taking off become Shorts. Lowers the risk of age-restricted or advertiser-unfriendly Shorts, and keeps the channel from repeating itself. |
| Candidate score | View velocity times the boosts: `view_count / max(age_hours, 1) × (1 + trending_boost + pinned_boost)`, where `trending_boost` (default 0.5) applies when the clip's game is in today's top 20 games and `pinned_boost` (default 0.5) when the clip's streamer is pinned; each is 0 otherwise. A clip whose score is below `min_score` is dropped (the floor's default is an open question). The top `candidates_per_day` (default 12) by score go on; ties break on newer `created_at`. | Rewards a clip that is taking off today over an older one with more total views. The boost alone does not put every pinned clip above every other clip; whether pinned clips sort first outright is an open question. Explainable on the review page, tunable in YAML. |
| No candidate | When no clip passes the virality bar, the filters and the score floor, the job ends as `skipped` with the reason ("no clip passed the virality bar today"). No alert and no Discord ping. The status page shows the reason. | A quiet day is normal; an alert would train the owner to ignore alerts. |
| Moment hints | After fetching (CLP-145), each candidate's audio gets loudness peaks from the existing `loudness_peaks` helper in `src/clipper/pipeline/fetch_audio.py`. The script prompt gets, per candidate, its score, its rank, its loudness peaks and its transcript. CLP-148 may use the same peaks to place the face zoom. | Tells Claude where the reaction is without a second model. |
| Learning from decisions | The owner's approve and reject decisions on past commentary Shorts go into the script prompt as examples, through the existing `feedback_examples` parameter (`build_user_prompt` and `select_highlights` in `src/clipper/pipeline/select.py`; no caller passes examples yet). View and retention feedback ([CLP-98](https://linear.app/tengdev/issue/CLP-98)) waits until about 20 commentary Shorts are published. | The owner's taste steers the script from the first week; view numbers mean little on fewer than about 20 Shorts. |
| Fetching clips | yt-dlp (its Twitch clips extractor) through the hardened runner in `clipper.pipeline.ytdlp`, video and audio, for the candidates only. A Twitch clip is fetched in its vertical format (yt-dlp formats `portrait-360` to `portrait-900`, the highest one available). The landscape format is fetched only when the clip has no vertical version. | The runner already handles timeouts, the environment allowlist and format errors. A vertical clip fills the 9:16 frame without a crop. |
| Transcripts | Local faster-whisper on each candidate's audio, word timestamps, same model settings as clips. | Free; the script may only state what the transcript or metadata shows. |
| Script | One `claude -p` call per day, plus at most one repair call, with the channel's prompt (the first one is `src/clipper/pipeline/prompts/commentary_gaming_v1.md`; a channel's `prompt` names the file). The call goes through the `claude_cli` selector on the owner's Claude subscription (see "Selector"). It returns up to `stories_per_day` (default 3) stories as JSON validated against a pydantic schema (`clipper.commentary.script`): `hook` (≤ 12 words, the hook card), `lines` (our commentary lines, each with `text`, `time_s` on the Short's own timeline, and `kind`: `spoken` or `callout`), `cards` (optional full-frame script cards or stills, each with `text`, `after_clip` and `duration_s` ≤ 4 s), `title` (≤ 70 characters, names the streamer and the game), `description` (the code adds the credit lines, see "Attribution"), `hashtags` (3–5, no generic reach or paid-partnership tags), `clips` (an ordered list of `{clip_id, start_s, end_s}`, `clip_id` being a Twitch clip id, each excerpt ≥ 1 s), and `format` (`hook_type`, `structure`, `topic`; the rendering stage adds `palette`). `hook_type` is one of `question`, `stakes`, `quote`, `bold_claim`, `numbers`; `structure` is one of `play_by_play`, `story_arc`, `ranking`, `versus`, `hot_take` (the prompt defines each). **Length** (owner, 2026-11-26): 8–12 commentary lines per Short (spoken lines and callouts together), each ≤ 10 words, and 40–75 spoken words in all; with the callouts, one of our lines is still on screen at least every 4 s. Title, description and hashtags follow the SEO rules of `src/clipper/pipeline/prompts/playbook/universal.md` ("Titles, captions and hashtags per platform": lead with the searched keyword, 3–5 specific hashtags, no generic reach tags), restated in the prompt with the credit lines as the one allowed link. Every channel game needs its Twitch `game_id`: a game without one fails the day before any call, with a message to run `clipper resolve`. A reply that is not `{"stories": [...]}` is asked for once more; invalid twice, the worker retries the stage, and on the job's last attempt the day is skipped with one alert. **Repair call** (2026-11-26): when fewer than `stories_per_day` stories are kept and at least one dropped story is fixable (schema, length, line gap or spoken-line spacing, title, runtime or clip plan, links or mentions), one more call in the same run sends the first prompt plus those stories with their exact reasons and asks for corrected versions, which go through every check again (their clips and formats may not repeat a kept story's). A profanity, rotation or name-grounding drop is never repaired. One run of the stage makes at most 2 calls: when the invalid-reply retry used the second call, there is no repair. A worker retry of the stage (an invalid reply twice, or a storage error) is a new run with its own 2 calls, within `MAX_ATTEMPTS`. The repair prompt also lists the clips and formats of the stories already kept, since the call does not see the first reply. A repair call that fails, is refused or returns invalid JSON leaves the first result as it was. The prompt asks the model to count the hook's words (≤ 12) and each line's words (≤ 10) before answering. Each dropped story's reason is logged and written, with the reply, any repaired stories and the number of calls, to `script.json` in the job's media dir. | One call keeps the subscription use small and lets Claude pick the best stories across all candidates. The SEO pass is part of the script, so it needs no manual step. 8–12 lines of at most 10 words keep a line every 4 s over 28–38 s without talking over the whole clip. |
| Clips first | Enforced in code after the script call (`clipper.commentary.script`); a story that breaks one rule is dropped with the reason logged: streamer clips fill the frame for ≥ 70 % of the runtime; script cards and stills take ≤ 20 %; our commentary appears at least every 4 s (a spoken line over the clip or a caption callout), measured between line start times from the Short's start to its end; spoken lines, in time order, do not talk over each other: each one's start plus its words at 3.8 words/s (Kokoro at speed 1.15) ends by the next spoken line's start + 0.1 s and by the end of the Short; runtime 28–38 s (the clips' seconds plus the cards'); speech (our first spoken line or the streamer's first word, from the clip's word timestamps) starts by 0.3 s; the plan uses only the day's usable candidates, within each clip's duration, and no clip twice in a day; the title names a streamer and the game of the story's clips, as whole words in any letter case ("Rust" is not in "Frustrating"), and a clip's streamer may be named by login, display name, the login without a trailing `_` or `_` plus digits when 3 or more letters or digits are left and the rest is not the clip's game or a plain word such as "chat" (`caseoh_` as "CaseOh"), or the channel's pinned name for that login (3 or more letters or digits), which the prompt shows for a pinned candidate and which also counts as named in the clip (CLP-146, 2026-12-08); every known streamer and game name in the script, title, description or hashtags appears in the story's own clips (transcript, title, streamer or game). A hashtag is read word by word, with CamelCase and digits split (`#xQcGTA6` names xQc and GTA 6). Known names are the streamers of the candidates the prompt shows, the channel's pinned and excluded streamers, and the channel's games with their aliases; a name outside that list is left to the reviewer. The hook card is an overlay on the first clip and takes no frame time. When candidates existed but no story is left, the day is skipped with the reason and one alert (see "Failure"). The reviewer checks the remaining claims. | Clips are what viewers came for. A line of ours every 4 s keeps each Short original under the 2026-10-01 Shorts originality update, which demotes clips with nothing of the channel's own. |
| Rotation | Hook, structure and palette rotate against the channel's last 5 Shorts. The script prompt always gets the `format` of those 5 Shorts. Code drops a story when its `hook_type` equals the most recent Short's `hook_type`, or when its (`hook_type`, `structure`) pair appears among the channel's last 5 Shorts (owner, 2026-11-26). A story kept earlier in the same reply counts as a more recent Short. The last 5 Shorts are the channel's latest commentary stories (current version) of days before the job's day, newest first by day (the `item_id` date) and then by rank, so a retried older day never counts as the latest Short, without rejected or archived ones and without stories whose day was skipped or failed before they were rendered. The palette never drops a story: the render picks one not used in the last 5. The format is stored in `commentary_stories.format` (migration `0012`), which the insights tags read. | Keeps the channel from looking templated (the inauthentic-content policy). |
| Quality gates | Built in CLP-146 and CLP-149. `better-profanity` (0.7.0, MIT, its default word list; CLP-146) checks the script (hook, lines, cards), title, description and hashtags. A hashtag is checked word by word with CamelCase and digits split, and a one-case part of 6 or more letters that starts or ends with a common swear stem (fuck, shit, bitch, damn, hell, crap, piss and a few more), once the channel's known game and streamer names are taken out, trips it too: `#whatthehell` trips it; `#shellshock`, `#arsenal` and `#helldivers2` (with Helldivers 2 a channel game) do not. A one-case hashtag names a known streamer or game only when the name starts or ends a part (`#xqcgta6` names xQc; `#frustrating` does not name Rust). The title and description may hold no links, web addresses or @mentions (`metadata.links_or_mentions`) and no generic or paid-partnership hashtags written into the text (`#fyp`, `#ad`); the credit lines are added after this check. Titles and descriptions are stored cleaned (`metadata.clean_title`, `clean_caption`). Transcripts, clip titles and reviewer notes go into the prompt with `<` and `>` replaced by `‹` and `›`, so they cannot close the `<transcript>` fence. Mild swears ("hell", "damn", "crap") and words such as "drunk" trip it; game violence ("killed", "robbed", "shot") does not, and the prompt says so. A nudity check runs on 2–4 frames per clip with `onnx-community/nsfw_image_detection-ONNX` on onnxruntime (the licence of that ONNX copy is confirmed before use; NudeNet is rejected, AGPL-3.0 on GitHub). `imagehash` perceptual hashes skip clips that nearly duplicate one in an earlier Short. YouTube's limits are enforced before upload: title at most 100 characters and no `<` or `>`, description at most 5000 bytes and no `<` or `>`, tags at most 500 characters in total. **Built in CLP-149a** (2026-12-05) for commentary accounts: the publisher drops only control and invisible characters, then refuses (`PublishRejected`: `post_failed` with one alert, no upload) a title over 100 characters, a description (caption plus any hashtag line it adds) over 5000 bytes, `<` or `>` in either, tags over 500 characters counted as YouTube does (commas between tags, quotes around a tag with a space), more than 5 hashtags, or a malformed hashtag; nothing is cut or dropped. A hashtag already written in the caption (matched as a hashtag, so `#GTA6,` counts as `#gta6` and `#gta6clips` does not) is not added again. Clips accounts keep the earlier behaviour (title cut to 99 characters plus `…`, description cut to 5000 bytes, `<` and `>` dropped). Text stored on a clip version is fitted to each platform's limits when it is loaded (`coerce_variants`), so the review page already shows, and the approval covers, the fitted text. A story that fails a gate is dropped with the reason logged. | Catches what the clips-first rules cannot: words, images and repeats that would hurt the channel, and metadata YouTube would reject. |
| Attribution | Every clip is credited. On screen: "Clip: twitch.tv/&lt;login&gt;" (or "Clip: youtube.com/@&lt;handle&gt;" for a YouTube clip) while the clip plays. In the description: one credit line per clip with the clip URL, "Clip: twitch.tv/&lt;login&gt; https://clips.twitch.tv/&lt;clip id&gt;", added by the scripting stage after the model's text and built from the validated clip id, never from the model's text or the stored `url`. | Credits the streamer; helps a reviewer at YouTube see the commentary format. |
| Voice | **Kokoro-82M** through the `kokoro-onnx` package (onnxruntime, which faster-whisper already brings), the stock English voice `am_fenrir`, speed 1.15 (about 3.8 words a second; owner, 2026-11-26). Kokoro's temporary files go under a `TMPDIR` on the media volume (owner, option A, 2026-11-26). Model and voice files are fetched by `clipper.pipeline.tts fetch` (the stage fetches them on first use) and pinned by URL, size and SHA256 in code, like `local_asr fetch` and `reframe.MODEL_SHA256`. `voice_speed` (default 1.15, 0.5–1.35) is set per channel. `clipper doctor` checks they are present and match. A spoken line that would run past the next spoken line or the end of the Short is spoken faster, 0.05 at a time up to 1.35; if it still does not fit, it starts earlier, overlapping the previous spoken line's end (as placed) by at most 0.1 s, the same slack the script checks allow, and never before 0 s; if it still does not fit, the story is dropped (CLP-147, owner 2026-11-29). | Apache-2.0 model, commercial use allowed, CPU real-time factor around 0.5–0.7. No account, no per-character cost. It also pulls `phonemizer` (GPL-3) and loads espeak-ng (GPL-3) as a library; the image is not distributed, so this is noted, not blocking. Fallback voice: Piper (`piper-tts`, GPL-3 engine) with a voice from its COMMERCIAL_USE list, such as the CC0 `en_US-joe`. |
| Word timings | `kokoro-onnx` 0.6.1 returns timings itself: `Kokoro.create_timed()` gives per-phoneme `Timing(phoneme, start, end)` with the model files of the `model-files-v1.1` release (whose ONNX outputs are `waveform` and `duration`). Each script word is phonemized on its own and aligned to the returned phonemes, so each word gets its start and end. When the alignment fails, the line's speech span (from the phoneme timings, else the audible audio) is split over its words by letter count, and `voice.json` says `timing_source: proportional`. The pins (CLP-147) are the kokoro-onnx GitHub release `model-files-v1.1` assets `kokoro-v1.0.onnx` (SHA256 `beb0d184…df3a`, 325,505,369 bytes) and `voices-v1.0.bin` (SHA256 `bca610b8…7d`, 28,214,398 bytes). | Exact timings from the voice itself, without a second transcription; the captions component consumes the same word list. |
| Render sidecar | The render stage writes a valid render sidecar EDL next to the video (`<basename>.json`, as `clipper.render` does for clips). Since [CLP-121](https://linear.app/tengdev/issue/CLP-121) (lands on `dev` with [#97](https://github.com/TetengDev/automated-clipper/pull/97)), a post whose sidecar is missing, unreadable or invalid is held on every platform, at scheduling and at publish, because the AI disclosure flag is sent from the sidecar's EDL. **Shape** (CLP-148a): `composition: "CommentaryShort"`; `edl` is a summary EDL that `parse_edl` accepts: the Short's own video as `source` (`clips/<rank>/v<version>.mp4`, 0 to the runtime), the hook, every caption word on the Short's timeline, and `narration: {kind, engine, voice}` (`kind` is `generic_tts` only for a stock voice of the pinned Kokoro voices file: engine `kokoro-onnx`, the voice track's `voices_sha256` equal to the CLP-147 pin, and a stock voice name; any other engine, voices file or voice is `cloned_voice` and keeps the label). The full composition props (`clipper.commentary.render_plan.CommentaryProps`) sit beside it under `commentary`; `read_render_sidecar` reads only `edl`. | Without the sidecar, nothing shows whether the Short needs the AI label, so the post must not go out. |
| AI disclosure flag | YouTube's `containsSyntheticMedia` follows [YouTube's policy](https://support.google.com/youtube/answer/14328491). The generic Kokoro narration does **not** set it: generic TTS narration that does not imitate a real person needs no label. Any cloned real voice, and any realistic synthetic footage or image of a real person, **must** set it. Nothing may suppress a required label: no config key, override, review action or code path clears the flag when the sidecar EDL says it is required. **Two checks** (CLP-148a, `src/clipper/edl.py`): `requires_ai_label(edl)` drives the platform flags (`metadata.build_post_metadata`, `posting/repo.metadata_for`) and is true for an AI-generated hook voice, an AI-generated segment or a `cloned_voice` narration, false for `generic_tts`; `has_ai_elements(edl)` drives the campaign AI bans and stays true for any narration, so a narrated Short is never sent to a campaign that bans AI. | Labels what YouTube asks to be labelled, and only that. |
| Render | New Remotion composition `CommentaryShort`, 1080×1920, 30 fps, runtime 28–38 s. Speech (our line or the streamer's) starts by 0.3 s. A vertical Twitch clip plays full-frame; a landscape clip, used only when no vertical version exists, plays in the studio v5 window (1040 px wide, 16:9, from 470 px, rounded and ringed) over a blurred copy of itself that overscans the frame so the blur's edge stays off-frame. Our spoken lines play over the clip, with the clip's audio ducked under them. Captions sit at 55–70 % of the frame height: the streamer's speech in white, our lines in yellow. At reactions the frame zooms onto the streamer's face. Sound effects run at about 6 per 10 s. A short hook card opens the Short; script cards and stills stay within the 20 % share. The credit line, a rotating anti-copy watermark (built from the channel's icon, `assets/brand/random_gaming_yt/icon.png`, [CLP-155](https://linear.app/tengdev/issue/CLP-155); CLP-148 defines how it rotates), and the progress bar are on screen. Loudness −13 LUFS. Optional background music from `music_dir`, ducked to −20 dB under speech. **Settled in CLP-148a** (owner, 2026-11-29): a script card plays full-frame between clips; the end card (channel icon, name and a SUBSCRIBE pill) is an overlay on the last 1.5 s of the final clip and adds no time; the clip's audio is ducked by about −12 dB under our spoken lines and under the end card; the palette is the least recently used of three (yellow `#FFD400`, cyan `#00E5FF`, purple `#8B3DFF`) over the channel's last 5 rendered Shorts, earlier Shorts of the same day included, and is stored as `format.palette`; callouts are tilted stamps centred at 33 % of the height that stay, at any size and tilt, inside the landscape window and above 39 % (where a stacked vertical clip usually has its facecam seam), so they can share a frame with a white streamer caption, while one of our yellow lines owns the 55–70 % band whenever it is on screen; SFX are synthesized in code (`clipper.commentary.sfx`, a fixed seed) at 5–7 per 10 s (a whoosh on each cut, a pop on each callout and card, a ding when the end card lands, clicks to fill), 3 dB quieter under our voice; the watermark (icon plus `watermark_text`, 60 % opacity) moves every 8 s between the top corners and the left edge, never inside 55–78 % of the height. Mastering (`clipper.render.finalize_commentary`, the render spike's chain): gain plus a 4×-oversampled limiter at −2.6 dB iterated to −13 LUFS, a linear `loudnorm` pass, AAC with `-aac_coder fast`, then ebur128 on the file; when the true peak is above −1 dBTP the ceiling drops and the chain runs again (at most 3 tries). Remotion runs with `--offthreadvideo-cache-size-in-bytes=1073741824` for commentary renders only. Face zoom and music are CLP-148b (music deferred by the owner); the custom thumbnail is built in CLP-148b part 1 (see "Thumbnail"). **Settled in CLP-148b part 2** (2026-12-04; the plan on CLP-148 and its review): at the loudest `loudness_peaks` moments (at least 3 s apart, at most 3 per 10 s, never under the hook or end card) the clip punches in on the streamer's face for 1.4 s with a whoosh: a vertical clip by 1.15–1.6×, a landscape window by up to 5× (its clip is then pre-cut at 1920 px). The face comes from the pinned BlazeFace model in one hardened child per clip, sharing 240 s per Short; it must be seen in 3 of 5 sampled frames, and a face too big for 1.15× gets no zoom. A callout over a face moves to an upper slot (about 15–26 %); when no slot clears a zoomed face, the zoom is dropped and the callout stays (owner's pick). Any detection failure means no zooms in that clip and one warning; it never fails a Short. | Reuses `Captions`, `HookCard`, `ProgressBar`, `BlurredFill` and `FaceTrack` in `render/src/`. Face zoom and SFX at about 6 per 10 s are the owner's choice (2026-11-20) and override the editing playbook's cap of at most 1 SFX and 1 zoom per 10 s for this channel. |
| Rendering stage | `rendering` (CLP-148a, `src/clipper/pipeline/commentary_render.py`) renders each `re_rendering` story of the day from its voice track (`clips/<rank>/voice/v<version>/narration.wav` and `voice.json`, CLP-147) and its candidates' source files and transcripts. It shares the `max_concurrent_renders` slots (`.render_slots/` under the media root) with clip renders and reuses the clip render stage's failure counts (3 per story), budget and deferral rules. A rendered Short is attached to the story's version 1 in one transaction fenced on the job's lease (`clips_repo.attach_render`): `re_rendering` becomes `pending_review`, or `needs_attention` when a quality gate failed, and the files are published as `clips/<rank>/v<version>.{mp4,jpg,json}`. A story that cannot render (no voice track, a voice track that does not fit the runtime, props the composition rejects, 3 failed renders) is archived with the reason in the version's note, and its candidates' `used_by_clip_id` is cleared so a later day may use them. If no Short of the day renders, the job fails and the worker alerts. Brand files come from `assets/brand` (in the image, `CLIPPER_BRAND_DIR=/app/assets/brand`). | One fenced transaction keeps a Short from reaching review without its files, and a worker that lost its lease from publishing. Freeing the clips of a dropped story keeps good moments usable. |
| Thumbnail | The render stage also makes a custom 9:16 thumbnail. After the upload, the publisher sends it with the Data API's `thumbnails.set` (CLP-149). **Built in CLP-149a** (2026-12-05): once a commentary post is recorded as posted (uploaded now, or found by `lookup` after a crash), the posting stage resolves the thumbnail of the version the post was approved as (`clip_versions.thumb_path`, the `<basename>.jpg` next to the mp4) inside the media root and the publisher POSTs it to `https://www.googleapis.com/upload/youtube/v3/thumbnails/set?videoId=<id>` as `image/jpeg` (50 quota units; no new scope). Migration `0016` stores the outcome on the post: `thumbnail` is `set`; `failed` with a short `thumbnail_error` (the HTTP status with at most 3 of the API's reason codes that match `[A-Za-z0-9_.]{1,64}`, else `-`; the error type; or a file problem; never Google's message or a token); or `none` when the version has no `thumb_path` (no call is made). A `thumb_path` that is set but is not a file inside the media root (missing, or a link out of it) is `failed`. Clips accounts are not tried (NULL). The file is opened without following a link, without blocking on a FIFO, and only if it is a regular file; one of 2 MB or more or one that is not a JPEG fails without a call. A failure never fails, retries or defers the post; it sends one alert with the video's Studio link, `https://studio.youtube.com/video/<id>/edit`, to set it by hand. A post a crash left without an outcome (recorded posted, then the worker died) is tried once more by a later posting pass, between 10 minutes and 24 hours after it was posted; the outcome is recorded either way. **Built in CLP-148b** (owner picks, 2026-12-02): a Remotion still, `CommentaryThumb` (1080×1920 JPEG, under 2 MB), props from `clipper.commentary.thumb` (schema `render/schema/commentary_thumb.schema.json`). The background is one frame of a used clip, laid out as the Short shows it (a vertical clip full-frame; a landscape clip in the studio v5 window over its blurred copy): the frame 0.2 s before the loudest `loudness_peaks` entry that falls inside a used excerpt, never before that excerpt starts (peaks are in clip time, so a peak outside every excerpt is dropped), else the middle of the first excerpt; ffmpeg cuts it from the candidate's source file. Over it: 2–4 big words in the Short's palette with a heavy outline, kept inside the centre 1080×1350 (y 285–1635, below the landscape window), and the small channel icon (the watermark's icon) in the top-left corner of that centre; no publisher art or logos. The words are the script's optional `thumb_text` (2–4 words, at most 24 characters, asked for in the script prompt and stored in `commentary_stories.script`; a missing or bad value never drops the story: a value off those rules, with profanity, or naming a streamer or game that is not in the story's clips is blanked with one log line and the story is kept), else 2–4 whole words from the start of the hook within 24 characters, each word stripped of punctuation and quotes and trailing filler words dropped; a word is never cut. With no such words there is no still and the frame grab stays the thumbnail. The still renders after the video, in the same render slot, never beside it; the stage budget reserves it per Short (its frame cut, 30 s, and the still, a second Chrome launch, 120 s; it takes 11–13 s in the worker container). A stage budget spent at the still is not a thumbnail problem: it stops the render like any other step, and the stage resumes the Short later. It replaces `<basename>.jpg`, the file `clip_versions.thumb_path` already names (no migration; the review page and the janitor are unchanged), and the render sidecar's `thumbnail` records `made_by` (`still` or `frame_grab`) and the still's props. If the still fails, times out, or is 2 MB or larger, the mid-hook frame grab stays the thumbnail with one warning; a thumbnail problem never fails, retries or archives the Short. | A custom cover for the Shorts feed and the channel page, made with no manual step. |
| Music | Only files in the configured `music_dir`, which the owner fills from the YouTube Audio Library with the "Attribution not required" filter. These are used on YouTube only, until reuse on other platforms is checked. Ducking is a per-frame volume curve in Remotion (`interpolate`); loudness stays the existing two-pass ffmpeg `loudnorm`, with a −13 LUFS target for commentary Shorts. Empty or unset means no music. | No music the code cannot account for. |
| Dependencies | No dependency that needs PyTorch. Models run on onnxruntime, which faster-whisper already brings. | PyTorch adds about 1 GB to the CPU image. |
| Storage | Each story becomes a `clips` row under the day's job (`rank` 1..`stories_per_day`, status `re_rendering` until CLP-148 renders it, so it is never reviewable without a video) with its version in `clip_versions` (`start_s = 0`, `end_s` = runtime; title, description with credit lines as `caption`, hashtags, the prompt name as `prompt_version`). `commentary_stories` holds the version's `hook`, `script` (JSON `{"lines": [{text, time_s, kind}], "cards": [{text, after_clip, duration_s}]}`, plus `thumb_text` when the story has thumbnail words, CLP-148b), clip plan (`excerpts`: a JSON array of `{clip_id, start_s, end_s, at_s, candidate_id, login, url, source_kind}`, `at_s` being where the clip starts on the Short's timeline; this replaces the `after_sentence` shape in migration `0011`'s comment), clips-first figures (`guardrails`: `runtime_s`, `clip_s`, `card_s`, `clip_share`, `card_share`, `line_count`, `spoken_words`, `max_gap_s`, `speech_start_s`, `clip_count`) and `format`. The stage writes all of a day's stories, and each used candidate's `used_by_clip_id`, in one transaction fenced on the job's lease; a re-run that finds them stored makes no second call. `story_candidates` holds every discovered Twitch clip (unique on the Twitch clip id) with its score, whether its streamer is pinned, and the clip id of the Short that used it. `streamer_rankings` holds each day's trending-streamer ranking. These tables are in migrations `0011` and `0012`. New fields (for example loudness peaks or the thumbnail path) go in a later migration. YouTube moments (CLP-152) get their own storage in a later migration. | The review app, export, janitor and posting all key on `clips`; they work with no new path. |
| Review | The clip page for a commentary clip shows the script, each clip with a link to its Twitch clip, its score and rank, the clips-first figures, the day's trending-streamer ranking, and a checklist (facts match the clips, nothing sensitive, credit lines right). Approve is one tap. Reject and "regenerate with note" work as for clips; regenerate re-runs `scripting` for that one story with the note: CLP-146 provides `draft_stories(..., wanted=1, note=..., regenerate=<clip id>)` in `clipper.pipeline.commentary_script`, which writes and checks stories without storing them and lets the story reuse that Short's own clips; CLP-149 stores the result as the clip's next version (and decides how the day's other stories count for rotation). One Discord ping per day when the Shorts are ready: "N commentary Shorts ready". There is no auto-approve. **Built in CLP-149b** (2026-12-05); see "Review (CLP-149b)". | The owner's one manual step, from the phone. |
| Insights tags | At approval, the review app tags the post with `tag_post` (`src/clipper/insights/tags.py`, [CLP-154](https://linear.app/tengdev/issue/CLP-154)) from the story's `format`, clips and slot. | The insights page compares each Short with the channel's median, with no manual tagging. |
| Selector | Scripting runs `claude -p` on the owner's Claude subscription: the `claude_cli` selector (`Selector = Literal["api", "claude_cli"]` in `src/clipper/config.py`; the global default is `"api"`). The commentary path always uses `claude_cli`, whatever the global `selector` says. It never requires or suggests `ANTHROPIC_API_KEY`. The image already installs a pinned `claude` binary (`Dockerfile`). **Open risk:** the CLI must run headless inside the worker container, authenticated with `CLAUDE_CODE_OAUTH_TOKEN`; this is not yet proven for the commentary prompt. | The subscription has no per-call cost. |
| Posting | See "Posting for commentary accounts (CLP-149)". | |
| Channel check | `accounts.yaml` has an optional `channel_id` for YouTube accounts (set for every commentary account). Before an upload, the publisher compares it with the channel the refresh token belongs to (`channels.list mine=true`, which the duplicate check `_find_tagged` in `src/clipper/posting/youtube.py` already calls; 1 quota unit, cached with the access token). A mismatch pauses the account with one alert, like a rejected token. Built in phase 5 (see "Always-on requirements"). **Built in CLP-149a** (2026-12-05): for every enabled YouTube account with `channel_id` (commentary or clips), `YouTubePublisher` asks `channels.list part=contentDetails mine=true` once per access token (a refreshed token asks again; `lookup` reuses the answer) before the upload session starts. When none of the returned channel ids is the configured one (or the token has no channel), the account is paused exactly like a rejected refresh token: nothing is uploaded, its posts are deferred an hour at a time without counting an attempt, one alert names both channel ids, and the pause lifts when a different refresh token is configured (a `channel_id` fix takes a worker restart). A failed check fails closed: a quota error defers to the next quota day, any other error is a failed attempt, and neither uploads. The posting stage's lookup of an earlier upload (a retry, crash recovery) searches only the post's own account (`lookup_post`), so a paused commentary account never defers or alters a clips account's posts. | With several channels under one Google account, the OAuth Playground makes it easy to authorise the wrong channel; this stops a Short from going to the wrong channel. |
| Failure | Twitch errors defer the job with backoff. No candidate is a normal skip (see "No candidate"). When candidates exist but no story passes the clips-first rules or the quality gates, the job is skipped with the reason and one alert ("no commentary Short today: …"). TTS or render failures fail the job after the usual retries. | The owner learns about a broken day the same morning, and is not alerted on a quiet one. |

## Posting for commentary accounts (CLP-149)

Today three places keep commentary out of posting. CLP-149 lifts each one for commentary
accounts only:

1. `src/clipper/posting/scheduler.py`: `_clip_problem` refuses every account whose `content`
   is not `clips`, and its caller `schedule_for_clip` also requires
   `clip.creator in a.creators`. CLP-149 schedules a commentary clip only to the commentary
   account whose id is the job's `creator` (the daily job sets `creator = <account_id>`), and
   a creator's clip only to clip accounts, as today.
2. `src/clipper/posting/publishers.py`: `build_publishers` registers the YouTube publisher
   only for the accounts `_clip_accounts` returns, which are `content == "clips"`. CLP-149
   registers enabled commentary accounts too.
3. `src/clipper/posting/youtube.py`: `YouTubePublisher.publish()` refuses any account that is
   not in its `account_ids`. Item 2 puts the commentary accounts in that list.

CLP-149 keeps the CLP-115/CLP-120 behaviour: the approved slot is kept in `posts.publish_at`
(migration `0013`), YouTube uploads ahead as private with `publishAt` set to the slot, and a
post never goes live before its slot. On approve, the scheduler picks the slot. After the
upload, the publisher sends the custom thumbnail with `thumbnails.set`.

A commentary account posts at most 3 Shorts a day, at least 2 h apart: `posts_per_day: 3`,
`min_gap_minutes: 120`. Today a commentary account defaults to one post a day
(`COMMENTARY_POSTS_PER_DAY = 1` in `src/clipper/accounts.py`) in the US YouTube windows
(10:00–11:00 and 13:00–14:00), which hold only 2 posts 2 h apart. CLP-149 changes the
default to 3 posts and a 120-minute gap, in the windows 12:00–13:00, 15:00–16:00 and
19:00–20:00 New York time (see "Settled during the 2026-11-24 review"). The usual warm-up ramp still applies. Campaign rules (no AI content) stay away from this channel, and this
channel's TTS stays away from campaign accounts.

**Built in CLP-149a** (2026-12-05):

- Routing. A commentary Short is a clip whose job has `platform = 'commentary'`.
  `schedule_for_clip` schedules it only on the enabled commentary account whose id is the
  job's `creator`; a clips account (campaign or not) never gets one, even one that lists
  that id as a creator, and a creator's clip never goes to a commentary account. The
  publish-time guard (`publish_problem`) and `clipper posts recheck` apply the same rule
  ("account X posts clips, not commentary Shorts"). A commentary Short's creator is its
  account id, not a creator in `creators.yaml`, so only its stored `sensitive` flag counts:
  approve stays one tap, and a flagged Short is never posted.
- Publishers. `build_publishers` registers every enabled YouTube account, commentary ones
  included, on the YouTube publisher, with the commentary ids and each account's
  `channel_id` (see "Channel check").
- Plan. A commentary account defaults to `posts_per_day: 3`, `min_gap_minutes: 120`,
  windows `12:00-13:00`, `15:00-16:00`, `19:00-20:00` and timezone `America/New_York`,
  whatever its market; values in `accounts.yaml` win, and the warm-up ramp applies.
- Studio details. A commentary upload's `videos.insert` body adds `snippet.categoryId`
  `"20"` (Gaming), `snippet.defaultLanguage` and `snippet.defaultAudioLanguage` `"en"`,
  `status.license` `"youtube"`, `status.embeddable` and `status.publicStatsViewable`
  `true`. A clips account's body is unchanged (category `"24"`).
- YouTube limits and the thumbnail: see "Quality gates" and "Thumbnail".
- Insights tags. Approval tags a commentary post like any YouTube post (CLP-154).
- Go-live hold (owner, 2026-12-05). Until [CLP-150](https://linear.app/tengdev/issue/CLP-150),
  the shipped `random_gaming_yt` keeps `enabled: true` (disabling it would also stop its
  daily job) and has `warmup_start: 2099-01-01`. Before its warm-up starts an account has
  no posting day, so the daily Shorts reach `pending_review` but an approved one is not
  scheduled and nothing is uploaded. CLP-150 sets `warmup_start` to the go-live date, which
  starts the 14-day ramp. A Short approved during the hold is not scheduled later on its
  own: once exported its page has no approve button (the approve route would still
  schedule it if posted to again), so CLP-150 must reschedule any it wants to post.

## Review (CLP-149b)

**Built in CLP-149b** (2026-12-05; owner picks the same day: the checklist is shown, not
required; rotation on regenerate excludes the version it replaces; 3 regenerates per Short;
after review: interruptions do not count, the rotation window stays as built, the ping
counts `needs_attention` Shorts too).

- **Clip page.** For a commentary Short (job `platform = 'commentary'`) the clip page
  (`clipper.review.commentary`, `_commentary.html`) shows: the hook; the script as one
  timeline, each line marked ours (spoken or callout) or the streamer's (the transcript
  segments inside each used excerpt, read from `candidates/<id>/transcript.json` and placed
  at `at_s`); the cards; each used clip (streamer, clip title, a Twitch link built from the
  validated clip id with `clip_url`, never the stored `url`, its score, its rank and the
  excerpt range); the clips-first figures (`guardrails.clip_share`, `max_gap_s`); the
  day's trending-streamer ranking (`streamer_rankings`); the thumbnail; and the checklist
  (facts match the clips, nothing sensitive, credit lines right), which is shown but not
  required: approve stays one tap. A clip's **rank** is its place among the day's
  candidates that passed the filters (`skip_reason IS NULL`), in the day's order: pinned
  first, then score, then the newer clip (`discovery.day_candidates`, used clips
  included). Everything is autoescaped; an unreadable story row shows less, never an
  error. Queue cards mark a commentary Short with a "Commentary" badge. Ordinary clip
  pages are unchanged.
- **Regenerate with note.** A note field (at most 500 characters, `MAX_NOTE_CHARS`) and a
  button, shown while the Short is `pending_review`, has had fewer than 3 regenerates and
  its day's job is `clips_ready`. `POST /clip/{id}/regenerate` checks the same rules
  (`clipper.commentary.regenerate.request_regenerate`) in one `BEGIN IMMEDIATE`
  transaction, with the page's version, which is required (409 when stale, wrong status,
  at the cap, or the day still being made; 422 for a long note or a missing version; 404
  for an ordinary clip). Line breaks are stored as `\n` and count as one character, as
  the browser's `maxlength` counts them (it sends CRLF). It records a
  `commentary_regenerations` row (migration `0017`), moves the Short to `re_rendering` on
  its current version and writes a `regenerate` audit row. Every request counts toward
  the cap, a failed one too; an interrupted one is retried on the same row and uses no
  further attempt. After 3 the button is gone and reject still works. While a Short is
  `re_rendering`, approve, reject and the variant save are refused (409).
- **Worker design.** A request table plus a pass on the worker's job thread
  (`Worker.review`, run before each claim; `clipper.pipeline.commentary_regenerate`), not a
  new job kind: a regenerate belongs to a finished day, and a job kind would fight the
  `(platform, item_id)` key, the item-id pattern and the stage chains. The pass claims the
  oldest due request under the **day's job lease** (the day is `clips_ready`, so no stage
  claims it; the claim counts no attempt), which gives it the framework's fencing as is
  (`hold_lease`, `lease_heartbeat`, `--recover-id`); requests of one day run one at a
  time. The lease is 5 minutes, renewed every 75 s by the heartbeat, so a dead worker's
  request is picked up within minutes. It holds a shared render slot
  (`max_concurrent_renders`) for the whole attempt. It then runs
  `draft_stories(wanted=1, note, regenerate=<clip id>)` (the note fenced as untrusted, `<`
  and `>` replaced), voices the story (`commentary_voice.voice_story`) and renders it
  (`commentary_render.render_story`) as version N+1, and stores it in one transaction
  fenced on the lease: the `clip_versions` and `commentary_stories` rows (same credits and
  cleaning as the day's stories, `insert_story`; the sensitive flag carried), the new
  clips' `used_by_clip_id`, `current_version` = N+1 and `pending_review`, or
  `needs_attention` when a quality gate failed; the files are published last. A
  `run-worker --once` runs the due review work and still runs its one job stage.
- **Rotation window on regenerate** (owner, kept as built). The new story is checked
  against the day's other Shorts and then the channel's 5 Shorts before today: the window
  is (the day's other Shorts) + 5. The day's other Shorts are their current versions,
  without rejected or archived ones and without the version being replaced, and count as
  the most recent. For example, on a day of 3 Shorts a regenerate of one is checked
  against the other 2 and the 5 before today, 7 in all.
- **Fails safe; only real failures count.** A real failure is: no story passes the
  checks, the reply is invalid or refused, the script call fails or times out, voicing or
  rendering fails, the store conflicts (the Short changed, or a clip of the new story was
  taken by another Short), the channel is missing from `commentary.yaml`. The Short then
  goes back to `pending_review` on the version the reviewer saw, the request is `failed`
  with a short reason (shown on the clip page), one alert goes to the alert webhook, and
  the request counts toward the cap. A regenerate never archives a Short and never frees
  its candidates; the replaced version's clips stay marked.
- **Interruptions do not count** (owner, 2026-12-05). When the attempt is cut short by
  something that is not the Short's fault, the request goes back to the queue on the same
  row, the Short stays `re_rendering`, no attempt is used and no alert is sent: a busy
  render slot (retried after a minute); a stop or SIGTERM mid-run, or a worker that died
  (its lease ran out; the next pass of any worker requeues it), retried after 1, 2, 4, 8
  then 16 minutes (`stops` counts them); a deferral of the script call (the
  subscription's usage limit or credit, `_CreditDeferred`, or the daily LLM spend cap from
  `reserve_spend`), retried at the time the deferral names. **Bound**: at most 5 stops
  (`MAX_STOPS`; a 6th fails it, so a request that kills its worker every time gives up
  after about half an hour instead of crash-looping), and at most 48 hours from the
  request (`MAX_WAIT`): a queued request older than that, or a deferral that would end
  after it, fails. 48 hours covers the spend cap (until the next UTC midnight), the
  5-hour usage window and hourly credit retries, and equals how long the pipeline waits
  out a credit outage (`CREDIT_MAX_WAIT`). It does not cover a weekly usage limit (a reset
  days away): that fails the request at once, which counts, because a Short held back for
  days misses its posting windows and the reviewer can still approve the version they
  saw. Past the bound the request fails, alerts once and counts, like a real failure.
  Only the script call's deferrals are interruptions; a deferral from voicing or
  rendering is a failure. A regenerate's repair call lets a usage or credit deferral
  through (the day's stage keeps its first result instead).
- **A lost lease never deletes files.** The attempt's files (voice track, staged work
  dir, anything a failed publish left, the credit marker) and the TTS scratch dir are
  only removed inside a transaction that confirmed this worker still holds the day's
  lease; a worker that lost it writes nothing, deletes nothing and leaves the request to
  the holder.
- **Review expiry.** A commentary Short whose regenerate ended (done or failed) within
  `review_expiry_days` is not archived by the janitor until a full window after that, so
  a Short back on an old version is not expired right away. Ordinary clips are unchanged.
- **Daily ping.** `clipper.commentary.ping.ReadyPing`, on the same pass before the
  regenerates: when a commentary day is `clips_ready` with at least one Short in
  `pending_review` or `needs_attention`, one message goes to the pings webhook
  (`DISCORD_WEBHOOK_URL`, else the log): "2 commentary Shorts ready for review, 1 needs
  attention (<account>, <day>): <link>", each part left out when its count is zero ("1
  commentary Short needs attention (...)" on a day whose Shorts all failed a gate, which
  still pings). The link is `<CLIPPER_REVIEW_URL>/queue?status=pending_review&creator=
  <account>`, or `status=needs_attention` when nothing is pending; the review app had no
  configured base URL, so `run-worker --review-url` / `CLIPPER_REVIEW_URL` (optional, an
  http(s) URL without a user name or password; a value of only spaces counts as unset)
  was added, and without it the message has no link. `commentary_pings` (migration
  `0017`) holds one row per day with both counts (`pending`, `attention`), written before
  the send, so a restart, a regenerate or a second worker never resends it: `sent`,
  `logged` (no pings webhook: it only reached the log), `failed` (logged, never retried,
  never touches the job), `nothing_pending` (neither state: no message, ever), `sending`
  (the worker stopped mid-send; never resent), or `before_ping` (the migration's backfill
  of days already ready, so a deploy pings no old day).

## Config

The first channel is **Random Gaming** (`UCcMYw3Ae2crqXE2yzFBSUig`). The owner will add more
channels with other content later, so every commentary setting is per channel.

The channel's entry in `config/accounts.yaml`:

```yaml
  - id: random_gaming_yt
    platform: youtube
    content: commentary
    channel_id: UCcMYw3Ae2crqXE2yzFBSUig
    handle: "@RandomGaming-f3w"
    market: US
    timezone: America/New_York
```

`config/commentary.yaml`, validated by `clipper check-config`. The keys marked "new" and the
new defaults are added by CLP-144 (virality bar, score floor; shipped) and CLP-147 (voice
`am_fenrir` and `voice_speed`; shipped).

```yaml
defaults:                    # apply to every channel unless the channel's overrides change them
  run_at: "06:00"            # local time of the channel's account
  candidates_per_day: 12
  stories_per_day: 3
  trending_boost: 0.5        # the clip's game is in Twitch's top 20 today
  pinned_boost: 0.5          # the clip's streamer is pinned
  min_clip_views: 10000      # virality bar: at least this many views ...
  min_views_per_hour: 400    # new; ... or at least this many views an hour (10,000 / 24 h, rounded down)
  min_score: null            # new; score floor, default is an open question
  max_streamers_scanned: 50  # trending streamers kept from each day's scan
  excluded_game_ids: []      # added to the gambling categories the code always excludes
  voice: am_fenrir
  voice_speed: 1.15          # new; Kokoro speed, 0.5-1.35
  music_dir: null            # e.g. /data/music; null = no music
channels:
  - account: random_gaming_yt   # an accounts.yaml id with content: commentary
    source: twitch_clips        # discovery source; the only one at go-live
    prompt: commentary_gaming_v1
    games:                      # at least one
      - name: Grand Theft Auto VI
        aliases: [GTA 6, GTA VI]  # how YouTube titles name it (CLP-152)
        game_id: "1867279146"     # Twitch's id; `clipper resolve` confirms it
    streamers:                  # pinned: always scanned, pinned_boost; may be empty
      - name: Kai Cenat         # the first Twitch pin
        twitch: kaicenat        # login; user_id filled in by `clipper resolve`
      - name: IShowSpeed
        youtube:                # a YouTube streamer, scanned by CLP-152 after go-live
          handle: "@IShowSpeed"
          channel_id: UCWsDFcIhY2DBi3GB5uykGXA
    exclude_streamers: []       # Twitch logins or YouTube handles never used
    display_name: Random Gaming # end card name (CLP-148a); default: the account id
    watermark: true             # burn the moving watermark in (CLP-148a); default false
    watermark_text: null        # default: display_name
    icon: null                  # a PNG under assets/brand; default <account>/icon.png
    overrides: {}               # any default, for this channel only
```

Each channel names its account, its discovery `source`, its script `prompt` and that
source's inputs, and may change any default in `overrides` (for example another `voice` or
`run_at`). For `twitch_clips` the inputs are `games` (the Twitch categories the channel
covers, at least one, each with optional `aliases` and its Twitch `game_id`), `streamers`
(pinned streamers, optional, each with exactly one of a Twitch login or a YouTube channel)
and `exclude_streamers` (Twitch logins or YouTube handles never used). A new channel with
other content is a new `channels` entry and, if it needs one, a new source or prompt; the
stages stay the same. check-config rejects a channel whose account is missing, is not
`content: commentary`, or is used by two channels; a `twitch_clips` channel with no game; a
pinned streamer with both or neither of `twitch` and `youtube`; duplicate games, aliases,
game ids, logins, handles or channel ids; a login that is not a valid Twitch login; and a
streamer who is both pinned and excluded.

The games and the pinned list are the owner's call; the first game is Grand Theft Auto VI,
the first Twitch pin is Kai Cenat, and the full pinned list is in `config/commentary.yaml`.
A pinned Twitch streamer is found through Twitch. A pinned YouTube streamer, such as
IShowSpeed, is found by [CLP-152](https://linear.app/tengdev/issue/CLP-152) after go-live;
until it ships, check-config notes that the pin is not scanned yet. Either way, only the
streamer's moments of the channel's games count. A streamer who asks to be left out is added
to `exclude_streamers`, and their unused candidates are dropped.

## Phase 1 render spike

Remotion with Chrome, and Kokoro, inside the Linux worker container are unproven for this
composition. The image already fetches Remotion's pinned `chrome-headless-shell`
(`npx --no-install remotion browser ensure` in the `Dockerfile`), and clip renders work there, but an
earlier local batch of commentary renders hit a Remotion "Target closed" error. The spike
settles where commentary Shorts render before CLP-147 and CLP-148 are built.

**Test.** In the worker container built from the current `Dockerfile`, on the production
compose settings (`docker-compose.yml`):

1. Voice a 38 s script with Kokoro `am_fenrir` and get word timings from `create_timed`.
2. Render a throwaway `CommentaryShort` prototype from it: 1080×1920, 30 fps, 38 s, a
   vertical Twitch clip full-frame, captions in white and yellow, three face zooms, about 6
   SFX per 10 s, the watermark, then `loudnorm` to −13 LUFS.
3. Run step 2 three times in a row, and once with `max_concurrent_renders` renders at once.

**Pass criteria.** All of these hold:

- Every render finishes with no "Target closed" or other Chrome error, and no retry.
- Each output is 1080×1920 at 30 fps, 28–38 s long, at −13 LUFS ±1 with true peak at most
  −1 dBTP.
- Kokoro runs in the container and its timings line up with the audio.
- The container stays within its memory limit.
- The spike records the render time and peak memory of each run, so CLP-148 can size the job
  lease and `max_concurrent_renders`.

**Fallback.** If any criterion fails and the cause is not fixed within the spike, voicing and
rendering run in a render worker on the Mac host (outside Docker), sharing the media root
with the container. The container keeps discovery, scripting, review and posting. A Mac
render worker can be asleep, so phase 5's back-fill requirement then also covers renders.

## Always-on requirements (phase 5)

The goal is that approval is the only manual step. These gaps stop that today, and phase 5
closes them:

1. **Automatic recheck of held posts.** Today only `clipper posts recheck` (`recheck_held`
   in `src/clipper/posting/scheduler.py`) re-checks held posts. The worker must do it on its
   own.
2. **Retry or back-fill a missed day.** When the host was asleep or down at `run_at` until
   local midnight, that day gets no job: `src/clipper/commentary/daily.py` lines 9–10 say
   there is no back-fill. The monitor must retry or back-fill the missed day.
3. **Channel-ownership check before upload.** The "Channel check" decision above. It ships
   earlier, with CLP-149, before the first commentary upload (built in CLP-149a).
4. **Config reload without a restart.** Today `run-monitor` reads `accounts.yaml` and
   `commentary.yaml` once, at start. An edit must take effect without a restart.
5. **OAuth app "In production".** The Google OAuth consent screen must be published to
   Production: a Testing-mode app's refresh tokens expire after 7 days, which would stop
   uploads every week.

## Out of scope

- Hybrid clips on this channel, and any clipping-program campaign for it (later epic).
- Platforms other than YouTube Shorts for commentary (TikTok and Reels later, through the
  existing publishers).
- X as a discovery source, and open YouTube trending (`search.list`). YouTube (CLP-152) and
  Kick (CLP-153) come after go-live.
- Open trending discovery across all games (the scan covers each channel's games only),
  auto-approve, or a cloned voice. If a cloned voice is ever added, it must set the AI flag.
- Comments and community posts.

## Testing

- Unit tests with httpx `MockTransport` fixtures for the Helix calls (pagination, an expired
  app token, HTTP errors), scoring, the virality bar, the score floor, filters and the
  clips-first checks.
- The scripting stage with a fake selector returning fixed JSON, including invalid stories
  and stories that break the clips-first rules.
- The AI flag: a sidecar with generic Kokoro narration sends no flag; a sidecar with a cloned
  voice or realistic synthetic footage sends it; a missing or invalid sidecar holds the post.
- The TTS stage and a `CommentaryShort` render under the existing `slow` and `render` marks,
  so the nightly job runs them with the real Kokoro model and Remotion.
- Review app tests for the commentary clip page and the approve-to-schedule path, plus one
  browser test in the e2e job.
- Live acceptance, by hand: one real day on the owner's channel, from discovery to a public
  Short at its `publishAt` time.

## Stories

1. **Config, accounts and storage.** [CLP-143](https://linear.app/tengdev/issue/CLP-143)
   (shipped): `config/commentary.yaml` (per channel), `content:` and `channel_id` in
   `accounts.yaml`, migration `0011` (`story_candidates`, `streamer_rankings`,
   `commentary_stories`), the new job statuses, and the monitor creating the daily job.
2. **Twitch discovery.** [CLP-144](https://linear.app/tengdev/issue/CLP-144): the
   `discovering` stage: the game scan (Get Clips by `game_id`), pinned Twitch streamers'
   clips of the channel's games, the trending-streamer ranking, Get Top Games, Get Channel
   Information, the virality bar (`min_clip_views` 10,000, `min_views_per_hour`), velocity
   scoring with boosts, the score floor, filters, `story_candidates` and `streamer_rankings`
   rows, and the quiet-day skip. Extends `clipper resolve` to the channels' games and pinned
   streamers.
3. **Fetch and transcribe candidates.** [CLP-145](https://linear.app/tengdev/issue/CLP-145):
   the `fetching_sources` and `transcribing` stages for commentary jobs, vertical Twitch
   formats first, and loudness peaks per candidate.
4. **Script stage.** [CLP-146](https://linear.app/tengdev/issue/CLP-146):
   `prompts/commentary_gaming_v1.md` (prompt per channel) with the SEO rules, score, rank,
   loudness peaks, the last 5 formats and the owner's decisions as `feedback_examples`; the
   JSON schema; the clips-first checks; `commentary_stories` rows; the profanity gate; always
   on the `claude_cli` selector; at most one repair call. Skips the day until CLP-147 and
   CLP-148 ship (see "Script").
5. **Local TTS.** [CLP-147](https://linear.app/tengdev/issue/CLP-147):
   `clipper.pipeline.tts` with Kokoro ONNX and the `am_fenrir` voice, `tts fetch` with pinned
   hashes, the `clipper doctor` check, the `voicing` stage and word timings from
   `create_timed` (a proportional split by letter count as fallback), pinned to the `model-files-v1.1` files.
   Dockerfile and macOS setup.
6. **CommentaryShort render.** [CLP-148](https://linear.app/tengdev/issue/CLP-148): the
   Remotion composition (clips first, vertical full-frame, white and yellow captions, face
   zoom, SFX, rotating watermark), music ducking, −13 LUFS, the custom 9:16 thumbnail, the
   render sidecar EDL with the AI flag rule, and the `rendering` stage for commentary jobs,
   where the phase 1 spike says it runs.
7. **Review and posting.** [CLP-149](https://linear.app/tengdev/issue/CLP-149): the
   commentary clip page, checklist, one-tap approve, daily Discord ping,
   regenerate-with-note for one story, insights tags at approval, lifting the three posting
   exclusions (see "Posting for commentary accounts"), the 3-a-day 2-hour plan,
   `thumbnails.set`, and the nudity, near-duplicate and YouTube metadata gates.
8. **Setup guide and live run.** [CLP-150](https://linear.app/tengdev/issue/CLP-150): the
   "Commentary channel" section of `docs/DEPLOYMENT.md` (accounts below), the nightly slow
   test, and the first live day.
9. **Pinned YouTube streamers.** [CLP-152](https://linear.app/tengdev/issue/CLP-152), after
   go-live: discovery for pinned YouTube streamers through the existing YouTube source (RSS
   and yt-dlp metadata), game matching on titles and descriptions with the games' aliases,
   "most replayed" heatmap peaks as moments, clips from the existing section download, the
   "Clip: youtube.com/@&lt;handle&gt;" credit, and their storage.
10. **Kick discovery.** [CLP-153](https://linear.app/tengdev/issue/CLP-153), after go-live.
11. **Brand assets and anti-copy watermark.** [CLP-155](https://linear.app/tengdev/issue/CLP-155)
    (shipped): `assets/brand/random_gaming_yt/`.

## Build order

| Phase | Work |
|---|---|
| 0 | This spec update. |
| 1 | The render spike (see "Phase 1 render spike"). |
| 2 | [CLP-144](https://linear.app/tengdev/issue/CLP-144), [CLP-145](https://linear.app/tengdev/issue/CLP-145), [CLP-146](https://linear.app/tengdev/issue/CLP-146). |
| 3 | [CLP-147](https://linear.app/tengdev/issue/CLP-147), [CLP-148](https://linear.app/tengdev/issue/CLP-148). |
| 4 | [CLP-149](https://linear.app/tengdev/issue/CLP-149). |
| 5 | Always-on (see "Always-on requirements"). |
| 6 | [CLP-152](https://linear.app/tengdev/issue/CLP-152), [CLP-153](https://linear.app/tengdev/issue/CLP-153). |

[CLP-150](https://linear.app/tengdev/issue/CLP-150) (setup guide and first live day) closes
phase 5. Go-live follows it.

## Settled during the 2026-11-24 review

1. **Pinned first.** Clips by pinned streamers that pass the virality bar sort above every
   other clip; other streamers fill in only when a pinned streamer has nothing viral (owner,
   2026-11-19). `pinned_boost` still orders clips within each group.
2. **`thumbnails.set` scope.** No new scope is needed: `thumbnails.set` worked on a Random
   Gaming Short with the `youtube.upload` scope on 2026-11-19.
3. **Channel check timing.** The channel-ownership check ships with CLP-149, before the
   first commentary upload, not in phase 5.
4. **CLP-150 phase.** The setup guide and first live day are the last step of phase 5;
   go-live follows it.
5. **SFX source.** The approved sample Shorts used SFX synthesized in code, which need no
   licence. CLP-148 keeps that, or names any file it adds with its licence.
6. **Quality gates on commentary renders.** The CLP-74 gates (`src/clipper/pipeline/quality.py`)
   run on commentary renders with the commentary targets: −13 LUFS ±1 and speech by 0.3 s.
   Built in CLP-148a as parameters of `check_clip`; a commentary Short has no jump-cut joins,
   so the Whisper join check never runs on one.
7. **Posting windows** (owner, 2026-11-24). A commentary account posts in three windows,
   New York time: 12:00–13:00, 15:00–16:00 and 19:00–20:00 (lunch, after school, evening).
   They are moved once insights shows which publish hours do best, after about 20 Shorts.

## Open questions

Decided inside the named story, with the reasoning in its PR:

1. **Score floor** (CLP-144). The default `min_score`, proposed from the first week's scores.
2. **Script length** (CLP-146). Settled by the owner on 2026-11-26: 8–12 commentary lines
   per Short, each at most 10 words, 40–75 spoken words in all, voice speed 1.15 (see
   "Script" and "Voice").
3. **Rotation rule** (CLP-146). Settled by the owner on 2026-11-26: drop a story whose
   `hook_type` equals the most recent Short's, or whose (`hook_type`, `structure`) pair is
   among the last 5 Shorts; the palette never drops a story (see "Rotation").
4. **AI flag in the sidecar EDL** (CLP-148). Today `has_ai_elements` (`src/clipper/edl.py`)
   counts any synthetic hook voice as an AI element, which campaign AI bans also read. The
   commentary sidecar must record "generic TTS, no YouTube label" without weakening that
   check, while a cloned voice or realistic synthetic footage still sets the flag. The
   sidecar's `edl` must also pass `parse_edl`, and today's `EDL` schema describes one
   `source` timeline for the `Clip` composition. A Short built from several clips needs a
   schema that still validates there, or every post is held.
   Settled in CLP-148a: the sidecar's `edl` is a summary EDL of the finished Short with an
   optional `narration`, and the flag is split into `requires_ai_label` and
   `has_ai_elements` (see "Render sidecar" and "AI disclosure flag").

## Owner setup

One-time setup. After it, approval is the only manual step.

The channel is Random Gaming (`UCcMYw3Ae2crqXE2yzFBSUig`), owned through lbfilao@gmail.com.
Values go into `.env` on the worker host (or the local `.env` for a dev run), never into YAML
or chat.

1. **YouTube channel.** A Brand Account channel for the faceless brand (name, handle, avatar,
   banner), phone-verified.
2. **Google Cloud project.** YouTube Data API v3 enabled; OAuth consent screen published to
   **Production** (a Testing app's refresh tokens expire after 7 days); a Web application OAuth
   client: `YOUTUBE_OAUTH_CLIENT_ID`, `YOUTUBE_OAUTH_CLIENT_SECRET`. A refresh token for the
   channel from the OAuth Playground: `CLIPPER_REFRESH_TOKEN_RANDOM_GAMING_YT`. One OAuth client
   serves every channel; each channel has its own refresh token. Steps:
   `docs/DEPLOYMENT.md`, "YouTube publishing".
3. **Twitch developer application** at <https://dev.twitch.tv/console> (the Twitch account
   needs two-factor authentication): `TWITCH_CLIENT_ID`, `TWITCH_CLIENT_SECRET`.
4. **Discord.** Two webhooks: `DISCORD_WEBHOOK_URL` (review pings), `DISCORD_ALERTS_WEBHOOK_URL`.
5. **Review app login.** `REVIEW_PASSWORD_HASH` from `clipper hash-password`.
6. **Claude subscription token.** `CLAUDE_CODE_OAUTH_TOKEN` (already set locally), for the
   `claude_cli` selector. No `ANTHROPIC_API_KEY`.
7. **Games and streamers** for `config/commentary.yaml`: the games to cover (first: Grand
   Theft Auto VI), the pinned streamers (the owner's top ten on Twitch, Kai Cenat first, plus
   IShowSpeed on YouTube, chosen 2026-11-19) and any streamers to exclude.
8. **Music** (optional): 10–20 YouTube Audio Library tracks that need no attribution, in one
   folder mounted at `music_dir`.

No TTS account is needed.
