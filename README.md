# Baltic Awakening

A flavor and content mod for Victoria II focused on Estonia, from the 1836 start through the game's end. Everything is built on Heart of Darkness expansion engine and has been audited for stability against a clean game installation.

Content includes a historically accurate literacy start and dozens of decisions and events spanning the whole era: the national awakening (the Kalevipoeg, the song festivals, the Students' Society, the Land Reform), the Soomusrong armored train and its own unit type, and the young republic (the Kroon and Eesti Pank, the Kaitseliit and the Narva Line, the Treaty of Tartu). Estonia can also form the United Baltic Duchy through vanilla's cultural-union mechanic, and every decision and event applies to it as well.

To install, copy the `Baltic_Awakening` folder and the `Baltic_Awakening.mod` file into your Victoria II installation's `mod` folder, then activate the mod in the launcher. See the [releases](https://github.com/calebjamesrussell/Victoria-II-Baltic-Awakening/releases) page for downloadable versions.

## Playing with an AI advisor

`tools/vic2_advisor.py` turns a save file into a game-state brief you can paste into Mistral Large 4 (Le Chat or the Mistral API) for advice, and lists the mod's decisions available to your nation:

```
python tools/vic2_advisor.py "Documents/Paradox/Victoria II/savegames/autosave.v2" --format prompt --ask "What should I prioritize?"
python tools/vic2_advisor.py savegame.v2 --out brief.md --watch   # refresh as you play
```

It is read-only and never modifies your saves. Run `python tools/vic2_advisor.py --selftest` to verify the parser.

For live state without saving, `tools/vic2_observer.py` (Windows) can also read the screen or the game process memory:

```
pip install mss pynput                       # screenshot + hotkey support
export MISTRAL_API_KEY=...                   # vision calls (Mistral Large / Pixtral)
python tools/vic2_observer.py screenshot --ask "What should I do?"        # screen -> model
python tools/vic2_observer.py loop --every 10 --out obs.md --save autosave.v2
python tools/vic2_observer.py memory scan 812.3 --type float --state mem.json   # find treasury in v2game.exe
python tools/vic2_observer.py memory narrow 790.1 --state mem.json
python tools/vic2_observer.py memory track treasury 0x1A2B3C4 --type float --state mem.json
python tools/vic2_observer.py memory read --state mem.json
```

Memory addresses drift between game patches, so rescan each session. Screenshot mode only sees what is on screen. Single-player use only — do not read memory in multiplayer. Run `python tools/vic2_observer.py selftest` to verify the scanner and JSON plumbing. Save found addresses per game version with `memory profile-save hod-3.04` / `memory profile-load hod-3.04` (it warns if the executable changed).

### Teaching the advisor your playstyle

Every prompt can be logged to a play log, and past sessions are replayed as few-shot examples:

```
python tools/vic2_advisor.py save.v2 --format prompt --log sessions.jsonl --examples 3 --ask "..."
# after Mistral Large 4 answers, record it:
python tools/vic2_advisor.py --log sessions.jsonl --answer "White peace; rebuild first."
```

Once the log has enough answered sessions, `--export-finetune out.jsonl --log sessions.jsonl` writes a ready-made dataset in Mistral's fine-tuning format (one `{"messages": [...]}` JSONL line per session). Upload it via the Files API and start a job with `POST /v1/fine_tuning/jobs` on La Plateforme to fine-tune an eligible Mistral base model on your own games; check [docs.mistral.ai](https://docs.mistral.ai) for which models currently accept fine-tuning and current pricing (jobs have a minimum fee).

## Credits

- Main menu background: Mistral AI-generated original artwork in the style of a 19th-century Baltic seascape painting, created for this mod. No third-party copyright applies.
- Decision and event art: some are 19th century photos taken from Wikimedia Commons; others are created for this mod and filtered to match the sepia tone of Victoria II's own event art. No third-party copyright applies.
