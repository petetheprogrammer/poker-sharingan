# Poker Coach

Use the **Poker Coach** desktop shortcut to launch the new interface. The older **Sharingan Phone Coach** shortcut still works. Keep only one version watching at a time, since both write to the same local history.

## Share directly from Windows

Open **Poker Coach → Live table → Share screen**. Choose one of the following options to start reading the table immediately. You can also launch `python -B studio.py --share-screen` to open the picker.

* **Share window** follows the ReBet poker window. Make **ReBet | Poker** the active tab before opening the picker. If you switch tabs or minimize the window, Coach clears its read and waits for you to return.
* **Share display** reads the visible contents of one monitor. Put the game on that display and keep Coach on your other monitor.
* **Select area** lets you drag around the game on a display. Include the ReBet logo, the entire green table and the bottom buttons. Release to share or press Esc to cancel. The area stays fixed if you move the window.

Screen capture runs locally in the background. Everything in a selected display or area is visible to the reader, including windows that cover the game. Coach keeps recognized hand data and board crops in local History. It does not save a screen recording. **Change source** reopens the picker. **Stop sharing** ends capture. A new session requires a new selection.

Screen mode uses automatic opponent counts. Start before the blinds. **Top engine move** appears only after the cards, buttons and betting state agree on your turn. If Coach is waiting for the table, bring the game forward or try **Select area**. For manual card locations or a fixed opponent count, use **Share tab**.

Run `python -B check_screen.py` to test two virtual displays and area selection. With Playwright installed, `python -B check_screen.py --window` also tests a disposable game window. The checks use generated hands, temporary history and temporary settings.

## PokerStars on FanDuel

Open the six-seat desktop Hold'em table, then choose its window in **Live table → Share screen**.
The reader uses the green felt, four-color deck, and your seat at the bottom center. It reads
the stakes from the window title. For exact chip reads above a $1 big blind, display dollar amounts.
Keep Coach connected from the deal. It needs matching cards, stacks, wagers, and action buttons
before it can send a decision to SHARINGAN-2, the only decision engine for this source.
Table activity labels verified payments as bets, raises, or calls. A wager amount can appear
before Coach confirms the action.

After sharing a PokerStars table window, click **Auto-fold off** to turn it on.
When Coach verifies a Fold, it immediately shows a fixed two-second countdown.
It clicks once while the table timer confirms that the turn is still open.
Switching Auto-fold off cancels the countdown. A changed turn or focus clears
it. Coach skips the click if it cannot confirm the timer before the turn ends.
Stopping or changing the share switches Auto-fold off.

## Execute verified moves

Choose **Live table ? Share screen ? Share window** and select a ReBet
or PokerStars table. Click **Auto-play off** to enable it, then return the
game window to the foreground. Coach can click Fold, Check, Call, and a
visible Bet or Raise button whose amount matches the recommendation.
A raise that needs a slider, typed amount, or an unreadable price stays
manual. Coach shows a two-second countdown before each click. Switching
off Auto-play cancels it. If the move or window focus changes, Coach starts
a fresh countdown once the turn is verified again. Coach sends an action
once and waits to see it in the betting history before acting again on
the same hand.

**Auto-play** starts off with every window share. Click the toggle again
to stop. Opening History, changing the blinds, or ending the share
also switches it off. During a brief capture gap, Coach waits for a fresh
verified turn in the same window. Auto-play and Auto-fold are mutually
exclusive. On a live table, a click can place a wager. The auto-play
control is available only when Coach has a specific game window to verify.

## Read Rebet in Chrome

1. Open the green Rebet desktop table in Chrome. In **Poker Coach → Live table**, click **Share tab**. This pauses the iPhone connection and opens a local sharing page.
2. Click **Choose game tab** and select the Rebet tab in Chrome's picker. Return to the sharing page and click **Start Coach**. Leave that page open and return to your game. Chrome will ask for permission each time you connect.
3. In **Rebet desktop · Automatic**, keep the logo, entire felt, bottom center seat and controls visible. Compare the cards shown in Coach with the cards on the table. Start before the blinds to capture the betting sequence. Large, unobscured cards work best.
4. Use **Edit layout** to set the active opponent count if needed, or choose **Mark regions manually** and draw around both cards and the full five-card row. Manual boxes should include the complete white card faces with a little space around them. The reader uses Rebet's card artwork. It remembers the most recently accepted layout and offers saved manual marks at the same capture size.

Coach waits for matching card reads and clears results on a pause, layout change or video gap. Automatic mode counts visible card backs. With incomplete betting history it can still show card odds. A move needs verified stacks, bets, action order and visible turn controls. A pre-action checkbox never authorizes a move. Entering an opponent count manually selects odds only. Optional **Track bets and turns** uses the marked seat, wager, pot and button regions and the same verification rules.

**Stop sharing** closes the local connection. **Use iPhone** returns to phone mirroring. Chrome captures video only. Frames travel over loopback on this PC. Automatic tracking can save hand activity and the board crop in local History. The app does not store full tab recordings. If the sharing page is closed or refreshed, start a new share from Coach. If the tab is too small, enlarge the game window and recheck the corners.

**Top engine move** appears above your cards when two frames agree on the turn, price and legal betting state. Leave the opponent count on **Automatic** for moves. Keep the full table visible from the blinds. The reader recognizes printed chip amounts, the separate dealer button and the colored Fold, Check or Call and bet controls. A wider game window helps if small digits are unclear.

The number of players dealt in determines the engine. With a verified betting history, SHARINGAN-2 normally supplies the move for two to six players. For seven or eight, Coach first checks its separate local CFR models. Poker-Calculations can cover unsupported hands when the current amounts, active player, stacks and folds reconcile. Coach leaves the move blank when it cannot verify the current state.

Check **Table activity** for the source. **8-player CFR** identifies the eight-seat strategy. **8-player CFR + value** includes a postflop model. **8-player river search** means the hand started eight-handed and the local worker solved a restricted betting tree with two players left. This search can decline a hand when it lacks reliable betting evidence or cannot verify the calculation. A rejected translation to an unusual stack can try the earlier policy under the same safety checks. The new GPU flop and turn solvers and the table-history experiments remain offline.

See [Eight-player results](../eight-seat-tables/check/promotion/EightResearch.html) for the matched games, limitations and timing tests. [Player memory](../eight-seat-tables/PLAYER_MEMORY.md) explains which observations count. A partial hand never enters a player's statistics.

### How to tell when SHARINGAN-2 search ran

Look just below **Top engine move**. **Live search** means SHARINGAN-2 used a newly computed strategy for this decision. **Saved strategy** means the move came from the stored table. Coach requests search by default. The installed server normally searches on the turn and river. It can also search some unusual preflop raises. Regular preflop decisions and the flop use the saved strategy. A hand with little support in the stored strategy can still show **Saved strategy** on a later street.

For two to six players the SHARINGAN-2 search budget is 1.2 seconds. Loading the model, reading the hand and waiting for a search slot take additional time. If search times out or the server is busy, Coach requests the saved strategy once for the same hand and checks the result against the available actions. A changed hand, board or price invalidates the earlier result. A prepared move may appear immediately when it matches the verified turn. Search does not change seven- or eight-player routing.

Run `python -B -m unittest check_live_search` from this folder to verify the readers and failed-search handling on synthetic hands. To include local server checks, run `python -B check_live_search.py --server`. It sends synthetic examples to the installed SHARINGAN-2 service without capturing a screen or writing to hand history.

### Set the blinds

On **Live table**, click **Blinds · Auto** at the bottom left of the controls. Choose a preset or enter the small and big blind in table currency, then click **Apply blinds**. For a 25¢/50¢ table enter `0.25` and `0.50`. Each amount can have up to two decimal places. A manual setting stays visible for this Coach session across screen and tab shares. Check it when changing tables. **Use Auto** clears it, and restarting Coach also restores Auto.

Changing the stakes withdraws the previous recommendation immediately and rechecks the table without stopping capture. A visible conflict shows **Blinds disagree** and prevents a move. At an untouched opening, the matching blind total and one verified blind can recover the other unreadable label. The button does not control the poker site, the iPhone reader or manual card-only mode.

### Joining on the flop

In automatic screen or tab mode, Coach can recover a missed opening when the collected pot equals the minimum all remaining players and any folded blind must have paid. For example, at 0.25/0.50, six players reaching a 3.00 flop with chips left must have put in 0.50 each. The small blind completed and the big blind checked. Bets still in front of players belong to the flop and are checked separately. Two additional players who folded for free still count toward the original eight-player lineup.

Recovery assumes the standard two-blind game without antes, dead posts or rake. Without a preflop read, Auto considers the supported ReBet blinds (0.25/0.50, 0.50/1.00 and 0.81/1.62). A higher stake needs a manual setting or corroborating blind evidence from this hand, since a raise at lower stakes can give the same pot. Set the exact blinds for other stakes. If the rules differ, start sharing before the blinds and check the displayed amounts.

The history panel marks the opening **Inferred**. Coach requires two matching captures, a legal replay, visible balances and a confirmed turn. Ambiguous action order, missing chips and short all-ins prevent this recovery. Inferred openings are excluded from opponent tendency statistics. Run `python -B -m unittest check_flop_recovery` for the local replay and image tests.

While you wait, Coach keeps the confirmed cards and odds visible through brief gaps between frames. If a read is more than 0.6 seconds old, Coach hides the move and call price until a fresh read confirms them. A change in the cards or controls can withdraw the move sooner. After 1.6 seconds without a frame, Coach clears the hand and shows **Sharing paused** until video resumes.

For a local check, run `python -B -m unittest check_tab`. With Playwright installed, `python -B check_chrome.py --solver` uses a disposable Chrome instance and a synthetic table to test tab capture, slow frames, the top move, its removal when the turn ends, layout editing, odds and disconnection. The test uses temporary settings and history. It does not access your normal Chrome profile.

## Remember opponents on the desktop

With the local eight-seat reviewer installed, **History → Remember Rebet players locally** starts enabled. Share the Rebet window, a screen region containing the whole table, or a Chrome tab in automatic layout. Keep the entire oval, all seat labels and the bottom seat visible. The phone reader, demo and manual layout do not collect player profiles.

With player memory on, **Table activity** shows confirmed usernames for actions and **To act**. Earlier actions in the same hand update as each name is confirmed. Your seat stays **You**. Unreadable, changed or duplicate names fall back to seat numbers. Hover over a row to see the full name and action. Turning memory off returns the live feed to seat numbers.

The Players line shows confirmed opponents and current reveals. Keep sharing after you fold. When a new deal starts or sharing stops, Coach saves the observed hand. **History → Player profiles** opens the local reviewer. Choose the room and stakes, then **Profiles** for tendencies or **History** for individual deals. Click **Refresh** to pick up hands saved while the reviewer was open. The normal ten-hand Coach list and the player database have different retention periods.

Open **History → Shown cards** to see confirmed opponent cards grouped by deal across all ReBet stakes, including older hands and deals with unverified opening bets. Search for a username to see everyone who showed cards in the same deal. Use **Older** and **Newer** to page through the results. Recent linked hands also show a count and put the cards above the action timeline. The board beside a recorded decision stays on the street where the decision happened.

Keep the whole table visible until the next deal. Coach needs two matching captures of both face-up cards and a confirmed username. If a graphic touches the label, the visible text still has to match the same player's previously verified name. A brief flash, a single card or a muck can leave a reveal out. Cards shown after folding are kept for review only. They cannot establish a showdown or affect the strategy. Deleting the deal in **Player profiles → History** removes the linked cards on refresh.

A cropped name, blocked card corner, low-resolution video or uncertain seat change can leave a player out. If you spot an error, remove the deal in **Player profiles → History**. Turning memory off discards the current observation. Previous records remain on this PC until removed. The live move does not use player profiles. The optional eight-seat comparison is available in the offline reviewer.

**Save next reveal** is an optional one-time check while sharing. Click it in History to collect small card crops from the next visible opponent reveal. Click **Cancel sample** to disarm it. It can capture an unreadable rank for diagnosis. The PNG goes under `%LOCALAPPDATA%\PokerSharingan\eight-seat-tables\private` with a random name. No player photo, nameplate or screen recording is requested. Ordinary memory keeps structured observations only. The existing Coach archive still keeps its board preview.

Run `python -B -m unittest check_observer` from the Coach source folder to replay synthetic tables through the local reader and a disposable player database.

## Using the coach

- **Live table** connects to PhoneUse at startup. Pause stops capture and saves pending activity. Watching continues in History. To tap or swipe manually, unlock the phone and click **Enable touch** above the table. Wait until it says **Touch on**. Click it again to stop forwarding input. Coach also locks touch when you change tabs, lose the connection or receive no fresh video for two seconds. PhoneUse keeps its separate input setting. Coach never requests agent control.
- **Enable touch** opens the iPhone view for manual taps and drags. Rebet starts at 110% to enlarge the table. **Fit** shows the entire phone. Use **+**, **−** or Ctrl+scroll to zoom up to 200%. Scroll or drag with the right mouse button to pan. Coach remembers zoom separately for Rebet and other phone screens.
- **History** keeps the 10 most recent saved hands across both Coach shortcuts. Each new hand replaces the oldest one, even if it has a star or note. Switch between **Decisions first** and **Newest first**. Search for cards, actions, dates, player labels or notes. A decision shows the cards and any odds recorded at that point. The timeline image may include the final board. Activity-only hands can explain why no move was verified.
- **Practice saved hands** hides the recorded decision until you choose an action. It compares action types and ignores raise sizes. New seven- and eight-seat decisions qualify when the game state and visible controls were saved together. A single calculated move has no strategy percentages.
- **Try live demo** rotates between two generated examples. Touch is disabled in the demo.
- **Best-move overlay** shows the current recommendation in a click-through window. Fold is red, Call is blue, and Raise is yellow. Click **Move overlay** on the toolbar. Drag the preview and release to save, or press Esc to cancel. Right-click either overlay control to find **Reset overlay position**.

F11 toggles full screen. Ctrl+1 opens Live table. Ctrl+2 opens History. Ctrl+F searches History. Escape cancels a touch.

## Reading a Rebet hand

Coach uses the bottom-left seat on the portrait table. It checks both cards on consecutive frames and requires the board to extend the previously verified cards in order. A bad read hides the move. After one unreadable frame, the same cards and board on the same deal can restore prepared work right away. Check the cards against the phone before relying on a reading.

**Hand checks** shows whether the cards, board, betting and calculations are ready. If Coach joins a hand preflop, **Catching up** means it is checking the dealer, blinds, stacks, bets and folds against the order of play. When two reads confirm one legal sequence, normal calculations resume. On your turn the price must also match Check or Call.

If the first clear view comes after the flop, **Live odds** can show the verified price and pot odds without recommending a move. Coach withholds the price if an earlier all-in could have created side pots. A count labeled **visible** uses the opponents currently in view. Underlined cards mark the best five. **Board plays** means the hole cards do not improve the board.

With one or two players ahead, Coach prepares folds, calls and checks plus common bet or raise sizes for the last player. It keeps up to 12 temporary results. A move only appears when your actual turn, cards, bets and available controls match. Unplanned bets use a fresh calculation. Only real decisions enter History.

A visible fold when checking was free removes the player but keeps their earlier chips in the pot. Coach then uses Poker-Calculations for the rest of that hand because SHARINGAN-2 treats that situation as a check. When several fold badges disappear between frames, Coach can infer consecutive folds only for seats facing a bet. It checks unchanged stacks, commitments, turn order and the exact price to call twice. Inferred folds are labeled in Table activity.

## Understanding the numbers

- **Equity** includes your proportional share of ties. **Win** measures outright wins. **Split** measures ties for best hand. All three assume random opposing hands and exclude betting ranges, future folds, fees and side-pot payouts.
- The optional native CPU engine enumerates every heads-up outcome after the flop is dealt. This covers 1,070,190 deals on the flop, 45,540 on the turn and 990 on the river. It samples 65,536 deals for preflop and multiway equity. The fallback samples 8,192. **Details** shows the method and number of deals. A dash means data is missing.
- **Pot odds** shows the break-even percentage for calling. This is the call divided by the pot after calling. A gold marker shows this percentage on the equity bar. Coach hides the price for possible side pots.
- **Draw outs** counts distinct next cards that improve the hand category to a straight or better using a hole card. It excludes pair improvements, backdoor draws and cards that only improve the board. Hover for the cards or open **Details**. A draw can still lose.
- **Strategy mix** describes how often the strategy chooses each move. The showdown numbers are calculated separately and do not determine which move is shown.
- **Read** measures frame arrival through recognition. **Prepared** and **Live** measure time to match or calculate a move after verification. These timings exclude phone transport and painting the window.

## Local files and checks

The interface runs with Python 3.12 and PySide6. The installer copies the interface to `%LOCALAPPDATA%\PokerSharingan\coach-studio`. Qt is isolated in `studio-runtime`. The original `phone-coach` directory provides readers and service clients. The existing Rebet reader uses OpenCV and NumPy. The bundled `rebet-glyphs.npz` contains rank and suit templates. Coach stores previous hands in `logs\previous-hands.sqlite3`, stars, notes and theme in `logs\studio.ini` and errors in `logs\studio-errors.log`.

To build the optional CPU library with Visual Studio x64 C++ Build Tools, run `.\build_equity.ps1` from the source folder. Close Coach and run `.\install.ps1` to install the interface and the locally built `coach_equity.dll` if present. Without a compatible library, the existing Node calculator provides estimates. Live and background decisions use separate local workers that exit on pause or after a minute of inactivity. No GPU is required for the new odds engine.

Run `python -B -m unittest check_cards check_precompute check_live check_folds check_equity check_insights check_catchup check_reliability` to test synthetic cards, folds, late starts, background calculations, odds and video recovery. Native checks require the optional build. Run `python -B check_studio.py` for desktop checks with the local solver, fake video, a temporary archive and temporary settings. Set `TESTDIR` to an existing folder to save screenshots.
