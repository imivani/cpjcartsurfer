# Club Penguin Window Capture Tool

## What it does
- Finds a visible Chrome window whose title contains `Club Penguin` (customizable).
- Resizes the Chrome **client area** to `1920x1080`.
- Sends `Ctrl+0` to reset Chrome zoom to `100%`.
- Captures that window live and shows mouse coordinates relative to the captured window.
- Shows pixel color under cursor (`#RRGGBB`) and lets you mark bounding boxes.
- Labels non-gameplay circles (`quit chk A/B`, `play`, `resume trig`, `resume wait`, `close`) on the overlay.
- Adds bot controls:
  - `F1` starts steering logic
  - `F2` stops steering logic
- Steering checks pitch-black arrow pixels at:
  - `(670,542)` => turn **RIGHT**
  - `(1262,556)` => turn **LEFT**
  - default threshold: channel max `<= 8`
- Crash recovery:
  - if `(954,436)` turns white (near `#FFFFFF`), it presses `Space` to continue.
- Life tracking:
  - L1 `(515,262)`, L2 `(433,261)`, L3 `(358,267)` are expected gray (`#999999`).
  - If any life pixel drops off gray, it is treated as a crash event and `Space` is pressed.
- Score OCR:
  - OCR runs on score region `(1317,251)-(1570,332)` and shows parsed digits in HUD.
- Per-run stats logging:
  - On game-over close trigger, writes one CSV row with score, coins, crashes, turn counts, combo counts, and duration.
  - Default CSV file: `game_stats.csv`
  - Coins OCR region: `(916,386)-(1210,432)`
- End-of-run UI:
  - Close button point: `(1596,215)` (clicked only when light-blue trigger is visible)
  - Quit dialog markers: `(1230,295) ~= #006999` and `(1111,425) ~= #0280CD`
  - Resume trigger: `(952,514) ~= #0280CD`
  - Resume sequence (default):
    1) click `(1230,292)`, wait `1s`
    2) click `(1430,461)`, wait `4s`
    3) click `(864,569)`, wait `1s`
    4) click `(1394,855)`
- Disconnect recovery:
  - Trigger: `(949,473) ~= #FF6600` (orange)
  - Auto sequence (default):
    1) click `(93,61)`, wait `5s`
    2) click `(1177,938)`
    3) click `(958,730)`
    4) click `(1101,593)`
    5) click `(1113,608)`
    6) click `(1021,747)`, wait `5s`
    7) click `(981,576)`, then click `(1467,458)`
- Play menu state:
  - If `(1401,844) ~= #563718`, it clicks play at `(1401,844)`.
  - OCR is enabled only after this play click (default behavior).
- Mine room state:
  - Mine room is detected by `(815,224) ~= #AF9A49`.
  - If detected while not in gameplay, bot clicks `(1450,461)`, waits `4s`, then clicks `(864,569)` and continues into play flow.
- Unknown-room recovery:
  - If bot is not in gameplay and no known room is detected for `15s`, it runs:
    1) click `(361,955)`, wait `3s`
    2) click `(1357,601)`, wait `3s`
    3) click `(992,236)`
  - This path returns to mine room and normal flow resumes.
- Live dashboard UI:
  - Styled `Club Penguin Bot Dashboard` window with cleaner controls and analytics cards.
  - Runtime controls focus on the useful turn settings only:
    - reaction delay
    - turn hold
    - turn cooldown
    - signal mode
    - dark threshold
    - crash white min
    - life tolerance
  - Live analytics include logged runs, high score, average coins, last score, per-run crashes/turns/combos, and a recent coins trend graph.
- Combo engine:
  - Alternates tap sequences while gameplay is active:
    1) `Down`, `Space`
    2) `Space`, `Left`
  - Combo timing can be idle-wheel driven (default) using point `(1040,953)` and color `#848000`.
  - Idle triggers are latched so a pulse seen during a turn/lock is queued and consumed as soon as controls free up.
  - Turn arrows have priority and cancel queued combo taps/animation locks immediately.
  - Turn execution is: tap `Down`, then hold only the turn key (`Left` or `Right`).
- Bot timing defaults:
  - `0.5s` delay after detection
  - hold turn keys for `1.584s`

## Run
```powershell
cd "C:\Users\imiva\Desktop\Club Penguin Final"
python .\club_penguin_capture.py --title "Club Penguin Journey"
```

If your tab title is different, pass a different substring (example):
```powershell
python .\club_penguin_capture.py --title "Club Penguin Journey"
```

## Preview controls
- `F1`: start bot
- `F2`: stop bot
- `q` or `Esc`: quit
- `c`: save screenshot to `captures\`
- `b`: mark bbox start at current mouse position
- `e`: mark bbox end and print `x,y,w,h`
- `r`: reset bbox

## Bot defaults
- `--game-rect 280,175,1630,1020`
- `--right-point 670,542`
- `--left-point 1262,556`
- `--crash-point 954,436`
- `--life1-point 515,262`
- `--life2-point 433,261`
- `--life3-point 358,267`
- `--life-gray #999999`
- `--life-tolerance 24`
- `--score-rect 1317,251,1570,332`
- `--coins-rect 916,386,1210,432`
- `--ocr-interval 0.25`
- `--stats-log game_stats.csv`
- `--close-point 1596,215`
- `--quit-point 1230,295`
- `--quit-hint-point 1111,425`
- `--quit-color #006999`
- `--quit-hint-color #0280CD`
- `--quit-tolerance 24`
- `--play-menu-point 1401,844`
- `--play-menu-color #563718`
- `--resume-trigger-point 952,514`
- `--resume-trigger-color #0280CD`
- `--resume-wait-point 811,436`
- `--resume-click1 1230,292`
- `--resume-click2 1430,461`
- `--resume-click3 864,569`
- `--resume-click4 1394,855`
- `--resume-step-gap-seconds 1.0`
- `--resume-step2-wait-seconds 4.0`
- `--mine-room-point 815,224`
- `--mine-room-color #AF9A49`
- `--mine-room-tolerance 24`
- `--mine-room-entry-click 1450,461`
- `--mine-room-walk-seconds 4.0`
- `--mine-room-yes-click 864,569`
- `--unknown-room-timeout-seconds 15.0`
- `--unknown-click1 361,955`
- `--unknown-click2 1357,601`
- `--unknown-click3 992,236`
- `--unknown-click-gap-seconds 3.0`
- `--disconnect-recovery` (enabled by default; disable with `--no-disconnect-recovery`)
- `--disconnect-point 949,473`
- `--disconnect-color #FF6600`
- `--disconnect-tolerance 24`
- `--disconnect-open-point 93,61`
- `--disconnect-open-wait-seconds 5.0`
- `--disconnect-ready-point 1177,938`
- `--disconnect-name-rect 786,716,1132,790`
- `--disconnect-name-fallback-point 958,730`
- `--disconnect-login-point 1101,593`
- `--disconnect-enter-point 1113,608`
- `--disconnect-confirm-point 1021,747`
- `--disconnect-pick-rect 310,910,420,997`
- `--disconnect-next-point 1344,606` (legacy; not used by default flow)
- `--disconnect-post-next-wait-seconds 5.0`
- `--disconnect-room-point 981,576`
- `--disconnect-start-point 1467,458`
- `--disconnect-white-min 245`
- `--disconnect-wait-timeout-seconds 25.0`
- `--ocr-after-play-only` (enabled by default; use `--no-ocr-after-play-only` to disable)
- `--auto-close-quit` (runs automatic close+resume sequence; disable with `--no-auto-close-quit`)
- `--tuning-ui` (enabled by default; disable with `--no-tuning-ui`)
- `--signal-mode dark` (black/dark arrow detection)
- `--dark-max 8`
- `--crash-white-min 245`
- `--reaction-delay 0.5`
- `--hold-seconds 1.584`
- `--combo-enabled` (enabled by default; disable with `--no-combo-enabled`)
- `--combo-interval-seconds 1.269` (used in timer mode)
- `--combo-animation-seconds 0.5`
- `--combo-tap-ms 2`
- `--combo-step-gap-ms 7`
- `--combo-use-idle-trigger` (enabled by default; disable with `--no-combo-use-idle-trigger`)
- `--combo-idle-point 1040,953`
- `--combo-idle-color #848000`
- `--combo-idle-tolerance 26`
- `--combo-idle-buffer-ms 10`
- `--space-tap-ms 70`
- `--space-cooldown-seconds 1.0`
- `--ui-click-cooldown 1.0`

You can override any of these from the command line.

## Notes
- Keep the Club Penguin tab active in Chrome before launching for easiest matching.
- Coordinates are reported in the captured window space (top-left is `0,0`).
- If no window is found, the script prints visible Chrome window titles so you can pick the right `--title`.
- OCR requires Tesseract:
  - Python package: `pip install pytesseract`
  - Tesseract engine must also be installed and on `PATH`.
