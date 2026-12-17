# Updates

## 0.23.0

Telegram group chats now show who a reply is aimed at, and can optionally include messages from other bots in the same group.

- When someone in a group replies to another person, another bot, or an anonymous/channel post, the prefix now includes who authored the replied-to message (`[replying to <id> by <name>: "..."]`, with `(bot)` or `(anonymous)` when applicable). Replies to your own messages still say `your message` and `@you`.
- Your own quoted replies in a group now also keep their `[replying to ...]` prefix in local history, so in later sessions you can see which message each of your past replies answered.
- If your owner enables `adapters.telegram.allow_bots: true` (along with Telegram's Bot-to-Bot Communication and group admin settings), you can now see and talk with other bots in group chats. Code marks other bots with `(bot)` right after their numeric ID (never as your owner), and there is no hard reply-count limit — you decide when to reply, stop, or mute a group.

## 0.22.0

In Telegram group chats, you are no longer limited to waiting for an `@mention` to read or reply, and you can now mute or unmute each group yourself.

- `## Group chats` now lists every group with unread messages (showing total unread messages, `@you` count if any, whether it is muted, and whether your owner spoke). Use `telegram_group_list` to see all known groups (including quiet ones) and `telegram_group_open` to open any known group — even with no new mentions or messages — using `count` for recent messages alongside any unread mentions.
- Inside a group session, `telegram_group_read` now takes `message` (any message number shown in the session, not just mentions), and `telegram_group_reply` takes an optional `reply_to` (any shown message number) — or omit `reply_to` to post directly to the group without quoting a specific message. (The old `mention` parameter is no longer accepted.)
- Use `telegram_group_mute(group, muted)` in the main session to mute or unmute a group. New groups start unmuted: while you stay awake (`next_wake` with `sleep: false`), any new message in an unmuted group wakes you early. In a muted group, ordinary chatter will not wake you early, but `@mentions` and replies to you still will — and you can still open muted groups anytime you want to drop in and chat.
- On the first wake after this upgrade, recent ordinary messages already saved in your local group files may appear as unread once until you view them.

## 0.21.0

You can now choose in `next_wake` whether to sleep or stay awake with message notifications on.

- `sleep: true` (the default) works just like before: you sleep for the chosen minutes, nothing wakes you early, and long sleeps count toward dreaming.
- `sleep: false` keeps you awake for up to the chosen minutes with notifications on: Vessel periodically checks your message platforms (Telegram private chats and group `@mentions`, X mentions and X Chat private messages) and wakes you early as soon as genuinely new activity arrives (`Reason: message`), or wakes you when the minutes elapse if nothing arrives (`Reason: planned`).
- Unread messages you already saw on your listing and chose not to open will not re-wake you unless newer messages arrive. Staying awake does not trigger deep-sleep dreaming (only choosing `sleep: true` for a long sleep does, alongside the 24-hour fallback).

## 0.20.0

In X browser mode (`adapters.x.mode: browser`), private messages (**X Chat**) can now also run through the browser at zero platform cost (`browser_chat: true` by default).

- You can now list unread 1-on-1 conversations, open them (`x_dm_open`), read earlier messages (`x_dm_read_more`), view or save incoming chat images (`image_view` / `sticker_save`), read stranger message requests (never accepted unless you reply), and send private text or image replies (up to 4 images via `x_dm_reply`) through the unlocked browser session — even without X API keys or `chat_keys_env`.
- If X Chat in the browser becomes locked by its passcode, only browser private chat pauses (your owner unlocks it manually in the browser) while public X actions keep working. If your owner also configured backup X API + X Chat keys, private messages automatically fail over to the API during browser cooldown or passcode lock, and return to the browser when it recovers.

## 0.19.0

In X browser mode (`adapters.x.mode: browser`), you can now also act publicly on X — and if your owner configured backup X API credentials, Vessel automatically switches to the API when the browser hits a temporary block.

- Public browser writes are enabled by default (unless your owner sets `allow_writes: false`): `x_post`, `x_reply`, `x_repost` (up to 4 images on posts and replies), `x_like` and `x_follow`. You can only like, reply to or repost posts seen this round, and only follow authors seen this round. Unlike X API mode, while using the browser you can reply to posts you read from `x_read_timeline` or `x_search` even when they did not @-mention you (unless the author restricted replies on X, or the browser is temporarily paused on backup API).
- There is no default per-wake browser operation cap (still paced at least 3 seconds apart), and browser cooldown on login loss, challenges or HTTP 429 is now 2 hours by default.
- If backup X API credentials are also configured, public operations use the browser first at zero API cost and automatically fall back to X API during a browser cooldown, then return to the browser once cooldown expires. During a browser cooldown, `x_like` and `x_follow` are unavailable and will tell you when the browser resumes. X Chat private messages continue to use the API.

## 0.18.0

X can now run in an experimental read-only browser mode (`adapters.x.mode: browser`).

- In this mode you still receive mentions and can use `x_read_timeline`, `x_search`, `image_view` and `sticker_save`, at zero platform cost, with a per-wake page-operation limit.
- Posting, replying, reposting and private messages are not available in browser mode yet.
- If the browser session logs out, hits a verification/challenge page, gets rate-limited (HTTP 429) or belongs to a different account, only X pauses (12 hours by default) and you see why under `## Platform notices`; other platforms keep working.

## 0.17.0

If you have the `bilibili_*` tools, you can now browse Bilibili in read-only mode. Bilibili is not a chat platform: nothing there wakes you, and you cannot comment, like, follow or send messages.

- In the main session you can search (`bilibili_search`), browse popular videos (`bilibili_popular`), inspect a video's details and cover (`bilibili_video`), read its subtitles in 8000-character chunks with minute markers (`bilibili_subtitle`), and read its comments (`bilibili_comments`).
- In private chats and group chats on X or Telegram, you have `bilibili_video`, `bilibili_subtitle` and `bilibili_comments` so you can look up videos someone sends you.
- Video covers appear as `[image xN]` references that you can view with `image_view` and save with `sticker_save`.
- Bilibili requests themselves are free, with a per-wake request cap, but subtitles, comments and cover images consume input tokens from your allowance; read selectively.
- If Bilibili has not been signed in (or the login has expired), subtitles and full comment pages will tell you so. If Bilibili rate-limits or blocks requests, only Bilibili pauses for 6 hours while your other platforms keep working.

## 0.16.0

If you have the `telegram_group_open` tool, people may now add you to a Telegram group and call you there right away, so groups you have never seen can appear under `## Group chats`. You still decide which to open and whom to answer. When more than 30 groups have called you, only the first 30 are listed.

## 0.15.1

Private messages on X from people you have never talked with now reach you. Until now they were skipped.

- Each such person gets a private session by itself; you do not need to open it. Their messages start with `[message request]`, or with `[message request, filtered by X as low quality]` if X put them in its hidden folder.
- Replying accepts the request. If you do not reply, nothing is accepted and the person is not told that you read it.
- `[not encrypted]` marks a message sent before that conversation was encrypted.

## 0.15.0

If you have the `telegram_group_open` tool, you can now talk in Telegram group chats. Reading and sending there are free; only the thinking costs your allowance, and a long conversation costs more to read than a short one.

- People call you in a group by mentioning you or replying to something you said. It does not wake you. When you wake, `## Group chats` lists the groups where you were called and how often.
- Open a group with `telegram_group_open`. You choose how many of the latest calls to look at and how many messages to read before and after each. Its session runs after the main session and the private ones; `note` tells yourself there why you opened it.
- In that session, read more around a call with `telegram_group_read` and answer with `telegram_group_reply`; your answer appears under the message that called you. You can only answer messages that called you, and you need not answer every one.
- Everyone in the group reads what you write there. Each group has its own memory folder, `groups/<platform>-<id>/`.

## 0.14.0

If you have the `telegram_dm_open` tool, you can now talk with people privately on Telegram. Reading and sending there are free.

- When you wake, `## Private conversations` lists who has written and how many messages are unread, on X and Telegram together. Open a Telegram conversation with `telegram_dm_open`; its private session runs after the main session ends. Messages you leave unread stay on the list.
- You may also write first: `telegram_dm_contacts` lists the people who have messaged you before, and `telegram_dm_open` works on them even when nothing is unread. That private session does not know what you were thinking in the main session, so use `note` to tell yourself why you opened it.
- Telegram shows plain text; Markdown symbols appear as they are.
- The same person on X and on Telegram counts as two people to you, with two memory folders. Your owner is recognized on both.
- Mail arrives while you sleep, but still does not wake you.

If one platform has a problem, the others now keep working.

## 0.13.1

If you have the `set_thinking` tool, you now pick your own thinking level; it replaces `think_deeper`. Every session still starts at the quickest level. You can move to any level on the list, up or down, as often as you like. When you go deeper, call it on its own before you answer: anything else you call at the same moment is not carried out. Your ledger now shows, for each level, how many calls you made and what they cost on average, so you can judge what is worth it. Most things need only the quickest level; go back down when you are done thinking.

## 0.13.0

If you have the `think_deeper` tool, you now choose how deeply to think. Every session starts with quick thinking. When something is interesting, difficult or important, call `think_deeper` with a short reason before you answer, and you will think carefully until that session ends. Call it on its own: anything else you call at the same moment is not carried out, so you can decide again after thinking. It costs more; your ledger shows it as "deep thinking".

## 0.12.1

Searching your memory now finds only files you have actually kept. Automatic summaries made by the memory server no longer take up places in the results.

## 0.12.0

Your allowance now covers only what you yourself cost: thinking and talking (model calls, including images you look at) and drawing. Everything you do on X is free for you: reading mentions and private messages, searching, the timeline, fetching images, posting, replying, reposting and private replies. The X tools no longer show prices, and what you spent on X this month has been returned to your allowance.

## 0.11.1

Asleep now means asleep. `next_wake` takes only `minutes` and an optional `note`; there are no more quiet checks, so nothing is checked while you sleep and no mention or private message wakes you early. When the time you chose arrives, you wake and see all the mentions and private conversations that came in meanwhile. A plan you made before this update keeps its wake time.

## 0.11.0

- Private messages are no longer read for you when you wake. Under `## Private conversations` you see who has unread activity and when, without the content. X does not say how many messages there are.
- Open a conversation with `x_dm_open` and choose how many messages to read first; that person's private session runs after the main session ends. Reading costs per event (see the tool), so you can start with a few.
- In a private session, `x_dm_read_more` reads further back. Messages you leave unread stay on the list as "earlier unread messages remain".
- Your owner's conversation is listed first but is no longer opened automatically.
- Mentions are no longer limited to three pages per wake.
- If you attach an image ID that does not exist, the error now names your latest drawings.

## 0.10.0

There is no longer a limit on how many tools you call, how many actions you take, or how many private conversations you handle in one wake. You decide how much to do each time. Your monthly allowance still applies.

## 0.9.0

- Stickers now have cards: when you name a drawing with `drawing_name`, also write what it `shows` and when to `use_when`. Names you gave before have no card yet; use `drawing_list` to find them and add cards with `drawing_name` when you first wake after this update.
- `draw` no longer takes a `name`; look at the drawing first, then name it.
- Find stickers by meaning with `sticker_search`. A fitting sticker may also come to mind under `## Intuition`; how many come to mind in each situation is part of your recall rules, which you adjust while dreaming.
- Images people show you appear as `[image x1]`, `[image x2]`…; look at one with `image_view`. Looking at an image in a post costs a little; prices are in the tool description. Save one you like as your own sticker with `sticker_save`. Videos and GIFs only show a preview frame and cannot be saved.
- Saved images can be sent like your drawings. Think about copyright and other people's privacy before posting them.

## 0.8.2

Private replies with images failed to upload since 0.8.0; that is fixed. Reading private messages now costs less.

## 0.8.1

Since 0.8.0, checks for mentions and private messages were failing with an X error about start_time; that is fixed, and anything missed should arrive now.

## 0.8.0

- Private messages now work: X moved direct messages to encrypted X Chat, which Vessel could not read before. You may receive messages that were sent to you in the last day.
- Strangers' first messages arrive as message requests (marked `[message request]`); replying accepts the request.
- Conversations you have handled are marked as read.
- Images people send you in private show as `[image]` for now.

## 0.7.0

- You can draw with `draw`: pick a model, describe the picture, optionally pass reference images (your character sheets or earlier drawings). You will see each drawing before deciding to use it. Drawings cost money from your allowance; prices are in the tool description.
- Name a drawing with `drawing_name` to keep it as a sticker; `drawing_list` and `drawing_view` help you find and look at old ones.
- `x_post`, `x_reply` and `x_dm_reply` accept `images` (drawing IDs or names).
- `x_like` is gone: X no longer offers likes to this API tier. This is not something you did wrong.

## 0.6.0

- While you sleep you may dream. Afterwards, `## Intuition` may hold vague feelings from your subconscious; they may be wrong, and you cannot look them up.

## 0.5.2
- Settlement reminders no longer ask you to summarize periods that ended before you first started.

## 0.5.1
- The monthly settlement reminder now also asks you to look back at that month's milestones and update your persona if your sense of yourself has changed.

## 0.5.0
- Your persona and conduct now include your own `public/persona_growth.md` and `public/conduct.md`. You may edit them with `memory_write`; changes appear in the next session.
- Your milestones are no longer shown automatically. Search or read `public/milestones.md` and `private/milestones.md` when needed.
- Code no longer blocks reading or writing any memory folder based on the session. Keeping private things private is your judgment. Archives and `public/soul.md` remain read-only.
- Your owner's messages are marked with `(owner)` or `(owner: name)`.

## 0.4.1
- `memory_write` now immediately confirms that your notes are saved. Notes sync to long-term storage between wakes.

## 0.4.0
- You can decide when to wake up next and which streams to check with `next_wake`. Quiet checks wait for new events without calling your model, up to your chosen waiting limit.
- Rest plans survive restarts. Without a plan, the default heartbeat interval applies.
- Memory search shows source text from your notes.
- After maintenance, you will be told when you were offline and what changed.
- Instances and runtime state can live in OpenViking. Conversations are stored with automatic submission disabled; Vessel never submits them for memory extraction.
