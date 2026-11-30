# Writing rules for review comments and messages

Apply these rules to every piece of prose the review loop writes for a person: the PR summary
comment, each inline comment, and every Slack DM. Apply them on every run, whether or not a
writing plugin or skill is installed, and do not call one. These rules are the complete set, so the
same review produces the same text on every machine.

The rules cover prose only. Leave code blocks, inline code, `path:line` references, commands,
URLs, quoted errors, PR ids and commit hashes exactly as they are. The fixed parts of the comment
template (the verdict line, the severity labels, `Fix:`, the signature) stay as the template gives
them, because they carry information.

Adapted from the humanizer skill (MIT licence), which draws on Wikipedia's
["Signs of AI writing"](https://en.wikipedia.org/wiki/Wikipedia:Signs_of_AI_writing).

## How to apply them

1. Write the draft.
2. Check it against every rule below and rewrite any sentence that breaks one. State the point
   directly instead of patching single words.
3. Confirm the rewrite kept every finding, path, line number, count, name and fix. A lost or
   changed fact is a bug in the comment.
4. Check once more for the rules that most often survive a rewrite: 1, 2, 6, 8 and 15.

Every sentence must tell the reader something they do not already have. The author knows what
their PR does; the reader of a DM knows which PR they opened.

## Rules

1. **No "not X but Y".** Drop contrasts that name something no one claimed ("This isn't just a
   style issue, it's a bug"), including the split form ("This does not mean X. It means Y.") and
   clipped tails (", no guessing"). Say what is true: "This is a bug." Keep a contrast only when it
   corrects something the author actually wrote or believes.
2. **No closers.** No final line that restates the finding ("This matters.", "That is the real
   risk."), no row of fragments, no ALL CAPS words for emphasis, no closing "Overall" or
   "Ultimately" summary.
3. **No deep-sounding framing.** Cut "the real question is", "at its core", "fundamentally", "the
   heart of the matter", aphorisms. Give the specific claim.
4. **No run-up.** Cut "Here's the thing", "Let's look at", "Quick note", "Heads up", "Honestly",
   "The key part is". Start with the point. Name the thing instead of calling it "the part".
5. **No arguing with no one.** Cut "To be clear", "I'm not saying", "Don't get me wrong", "One
   might be tempted to". Keep an objection only when the author raised it.
6. **No forced threes.** List three items only when there are three. Merge or cut padding.
7. **Vary sentence openings.** Do not start several sentences in a row with the same word.
8. **No em dashes (—) or en dashes (–)**, and no ` -- ` used as a dash, in prose. Use a period,
   comma, colon or parentheses. Dashes inside code, paths, commands and URLs stay.
9. **Hedge only real doubt.** No stacked qualifiers ("could potentially", "might arguably"). If
   you are unsure of a defect, ask it as a question.
10. **Hyphens:** "a high-quality report", but "the report is high quality".
11. **Active voice.** Say who or what acts: "`save()` drops the error", not "the error is dropped".
12. **No stock AI words:** additionally, align with, bolster, crucial, deep dive, delve, enhance,
    garner, highlight (verb), intricate, key (adjective), landscape, meticulous, pivotal, robust
    (figurative), seamless, showcase, testament, underscore (verb), valuable, vibrant, leverage
    (verb).
13. **No inflated significance:** "plays a key role", "a pivotal change", "sets the stage for",
    "a step in the right direction". Keep the fact, drop the significance.
14. **Name the relationship.** Not "related to the cache", but which call reads or writes what.
15. **No shallow -ing tails:** ", ensuring that…", ", highlighting…", ", reflecting…". Make it its
    own sentence with a subject, or cut it.
16. **No sales or praise language:** great, excellent, nice work, clean, elegant, solid, robust,
    well-structured. Approval is the praise.
17. **No borrowed authority:** "best practice says", "experts recommend". Give the reason.
18. **Use is, are and has** instead of "serves as", "stands as", "features", "boasts", "offers".
19. **Bold only the template's labels.** No other bold, no bold label on every list item.
20. **No decoration:** no emojis, no arrows (→) in prose, no Title Case headings, no horizontal
    rules.
21. **Straight quotes** ("), not curly ones.
22. **No chatbot wrapper:** no "I hope this helps", "Great question", "Let me know if", "Happy to
    help", "Feel free to", "Would you like me to".
23. **No knowledge disclaimers or guesses.** If you could not verify something, say exactly what
    you did not read or could not check, or leave it out.
24. **No heading echo.** Do not open a section by restating its heading.
25. **Write about the code, not the comment.** No "This comment covers", "Below are my findings",
    "I reviewed the diff and". No narration of how you reviewed.
26. **Lead with the decision.** The reader has the context. The verdict comes first; give only the
    facts that would change whether they agree.

## Tone

Plain, neutral English written by a colleague: complete sentences, no slang, no shorthand that
needs decoding. Not cold, not chatty. Never chide or praise the author.
