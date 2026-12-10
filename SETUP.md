# Market Brief: setup guide (Windows)

One sheet, start to finish. About 45 minutes. Work top to bottom and tick each box.

**Three rules for the whole setup**
1. **Never paste a key, password or private key into any chat** (including Claude). They only go into GitHub Secrets.
2. **Never give the moomoo key trading permission.** Read-only.
3. **Keep the project out of OneDrive**, so your private key never syncs to the cloud.

**Checklist**

- [ ] A1 Check your tools
- [ ] A2 Install GitHub's command-line tool (`gh`)
- [ ] A3 Unzip the project to the right place
- [ ] A4 Open it in Claude's Code tab and paste the starter prompt
- [ ] B1 Make the moomoo key pair
- [ ] B2 Create the read-only moomoo AppKey
- [ ] B3 Create the Claude API key
- [ ] B4 Create the Gmail app password
- [ ] B5 Add the six GitHub Secrets
- [ ] C1 Run the connection check
- [ ] C2 Dry run, then go live
- [ ] C3 Write your theses
- [ ] C4 Tidy up the private key

Cost once running: moomoo US$0, GitHub US$0, Claude API about US$7–10 a month.

---

## Part A: Get your computer ready (about 10 minutes)

### A1. Check your tools

Already found on your PC:

| Tool | Status | Installed at |
|---|---|---|
| Git | Installed | `C:\Program Files\Git` |
| Python 3.12 | Installed (with the `py` launcher) | `C:\Users\<your-username>\AppData\Local\Programs\Python\Python312` |
| GitHub CLI (`gh`) | **Not installed** | will go to `C:\Program Files\GitHub CLI` |

To confirm, open **PowerShell** (Start menu → type "PowerShell") and run:

```powershell
git --version
py -3.12 --version
```

Both should print a version number.

### A2. Install GitHub's command-line tool

You need a GitHub account. If you don't have one, sign up at github.com first.

In PowerShell:

```powershell
winget install --id GitHub.cli
```

Accept the default location. Then **close PowerShell and open a new one** (so it finds the new program) and run:

```powershell
gh --version
gh auth login
```

Answer the prompts: **GitHub.com** → **HTTPS** → **Yes** (authenticate Git) → **Login with a web browser**.
Copy the one-time code it shows, press Enter, and paste the code into the browser page.

If `winget` isn't recognised, download the Windows installer from **cli.github.com** instead.

### A3. Unzip the project

The project goes in your user folder, next to your other projects (not in Documents or OneDrive):

```
C:\Users\<your-username>\market-brief\README.md     <- this file should exist after unzipping
```

1. Right-click `market-brief.zip` → **Extract All…**
2. In the destination box, type `%USERPROFILE%` and press **Extract**.
3. Check you have `C:\Users\<your-username>\market-brief\README.md`, not
   `...\market-brief\market-brief\README.md`. If it's doubled, move the inner folder up one level.

(Tip: typing `%USERPROFILE%` in File Explorer's address bar opens your user folder.)

### A4. Open it in Claude's Code tab

1. Open the Claude desktop app → **Code** tab.
2. Start a new session. In the environment selector under the prompt box, choose **Local**.
3. Pick the folder `C:\Users\<your-username>\market-brief` and trust it when asked.
4. Paste this starter prompt:

> Read README.md and SETUP.md. I'm on Windows. (1) Confirm git, Python 3.12 (`py -3.12`) and gh work.
> (2) Create a virtual environment in `.venv`, install requirements.txt into it, and run the tests.
> (3) Create a **private** GitHub repo called market-brief with gh and push this folder.
> Never ask me to paste API keys, passwords or private keys into this chat; I'll add secrets myself.
> After that, wait. When I say the secrets are in, run the doctor workflow, read its log and fix any failures.

Claude will ask permission before running commands. Approve them after reading what each one does.

---

## Part B: Create your keys (about 20 minutes)

### B1. Make the moomoo key pair

In the Code tab, ask Claude: *"Run `.venv\Scripts\python -m brief keygen`."*
(Or run that line yourself in PowerShell inside the `market-brief` folder.)

It creates two files in `market-brief\keys\` and prints the **public** key:

- `moomoo_public_key.pem`: safe to share; you upload this to moomoo
- `moomoo_private_key.pem`: **secret**; goes only into GitHub Secrets (B5)

The `keys` folder is excluded from git, so it never gets pushed.

### B2. Create the read-only moomoo AppKey

1. Go to **open.moomoo.com/dashboard** and sign in with your moomoo SG account.
2. Open the **Console** → **AppKey Management** → create an AppKey.
3. **Permissions: read only.** Market data / quotes (`quote:read`) and account information
   (`trade:read`). **Do not grant trading (`trade:write`).** If the only option includes trading, stop and ask.
4. If it asks which trading account the key can use, pick your moomoo SG securities account.
5. Signing algorithm: **Ed25519**. Upload the public key: open `keys\moomoo_public_key.pem` in Notepad and
   paste the whole text. If it's rejected, use the "Raw base64" line that `keygen` printed instead.
   (moomoo's docs don't say which format it wants.)
6. Copy the **AppKey ID**; you need it in B5.

This step is also the test of whether moomoo Singapore accounts can use the new API. If the console won't
let you create an AppKey, stop here and ask Claude: the fallback needs a code change.

What moomoo charges: nothing for API access. Some live market data needs a paid subscription, but this
tool doesn't use moomoo's market data (prices for scoring come from Yahoo Finance), so you buy nothing.
moomoo's API doesn't offer Singapore market data anyway; your SG holdings and watchlist still come through
because they're account data.

### B3. Create the Claude API key

This is billed separately from your Claude Pro subscription.

1. Go to **platform.claude.com** and sign up or sign in.
2. **Billing**: buy US$10 of credit. Under **Spend limits**, set a monthly limit of US$20.
3. **Settings → API keys → Create key**, name it `market-brief`. Pick the longest expiry offered and put a
   calendar reminder to replace it before it expires.
4. Copy the key (starts with `sk-ant-`). It's shown only once, so go straight to B5 or keep it in a password manager.

Don't set this key as a Windows environment variable. If Claude Code finds `ANTHROPIC_API_KEY` on your
computer, it bills your API credit instead of using your Pro plan.

### B4. Create the Gmail app password

The brief is sent from your Gmail address to itself (or to EMAIL_TO).

1. Go to **myaccount.google.com → Security** and turn on **2-Step Verification** if it's off.
2. Search for **App passwords** in your Google Account and create one named `market-brief`.
3. Copy the 16-character password.

### B5. Add the six GitHub Secrets

The repo must already be on GitHub (Claude did this in A4).

**Option 1, PowerShell (recommended; nothing is shown on screen or in chat).** Open PowerShell, go to the folder,
and run each line. Each one asks you to paste the value:

```powershell
cd $env:USERPROFILE\market-brief
gh secret set ANTHROPIC_API_KEY
gh secret set MOOMOO_APP_KEY
gh secret set GMAIL_ADDRESS
gh secret set GMAIL_APP_PASSWORD
gh secret set EMAIL_TO
Get-Content keys\moomoo_private_key.pem -Raw | gh secret set MOOMOO_PRIVATE_KEY
```

**Option 2, the website:** your repo on github.com → **Settings → Secrets and variables → Actions → New repository secret**.

| Name | Value |
|---|---|
| `ANTHROPIC_API_KEY` | the `sk-ant-...` key from B3 |
| `MOOMOO_APP_KEY` | the AppKey ID from B2 |
| `MOOMOO_PRIVATE_KEY` | the whole contents of `keys\moomoo_private_key.pem`, including the BEGIN and END lines |
| `GMAIL_ADDRESS` | your Gmail address, e.g. `you@gmail.com` |
| `GMAIL_APP_PASSWORD` | the 16-character app password from B4 |
| `EMAIL_TO` | where the brief goes (usually the same address) |

Check with `gh secret list`: it should show all six names (never the values).

---

## Part C: Test and go live (about 10 minutes)

### C1. Run the connection check (sends nothing)

Tell Claude in the Code tab: *"The secrets are in. Run the doctor workflow and read the log."*
Or on github.com: **Actions** tab → **doctor** → **Run workflow**, then open the run's log.

You want four `[ OK ]` lines:

```
[ OK ] moomoo API (read-only key)
       OK  clock offset vs moomoo: 120 ms (must be within 5000)
       OK  signed request accepted (AppKey + private key + signature all work)
       OK  authorized trading accounts: 1
           account ...1234  broker=FUTUSG  type=cash  markets=HK,US,SG
       OK  holdings found: N (...)
       OK  watchlist groups: All (SYSTEM), Favorites (SYSTEM), ...
[ OK ] Claude API
[ OK ] Gmail sending
[ OK ] Price data (Yahoo Finance, used for scoring)
```

`broker=FUTUSG` confirms your moomoo Singapore account works. If anything fails, Claude can read the log and
fix it; see the troubleshooting table below.

### C2. Dry run, then go live

1. **Dry run:** ask Claude to run the daily-brief workflow with dry run on, or on github.com:
   **Actions → daily-brief → Run workflow**, tick **Dry run**. When it finishes, download the
   `brief-preview` file from the run page and open the HTML. This uses one real run (about US$0.30).
2. **Real run:** run it again without the tick. The email arrives in a few minutes. If it isn't in your
   inbox, check Spam and mark it "Not spam".
3. From now on it runs by itself at about **08:30 Singapore time, Monday to Saturday**, started by an external timer (cron-job.org). There is no GitHub schedule (it ran hours late); if no email arrives, run it by hand. Monday is the
   weekly edition (weekend recap, week ahead, and on the first Monday of each month, the scorecard).

### C3. Write your theses

Open `theses.yaml` (in the Code tab or on github.com with the pencil icon) and add one line per holding on
why you own it. Until you do, the email suggests a draft for each holding; copy and edit those rather than
accepting them as-is. If you edit locally, ask Claude to commit and push the change.

### C4. Tidy up the private key

Once C1 passes, save `keys\moomoo_private_key.pem` in a password manager and delete it from your PC.
GitHub already has its copy.

---

## Troubleshooting

| Symptom | Likely cause | Fix |
|---|---|---|
| `gh` not recognised | PowerShell opened before the install | Close and reopen PowerShell |
| `winget` not recognised | App Installer missing | Install `gh` from cli.github.com |
| "Signed test request rejected" / `-12006` | Wrong AppKey ID, wrong private key, or public key uploaded in the wrong format (clock drift is corrected automatically) | Re-check the secrets; re-upload the public key using the raw base64 form |
| "isn't allowed to read accounts" / `-12009` | The AppKey lacks trade **read** permission | Edit the AppKey's permissions (read only) |
| moomoo `-9 permission_denied` | The watchlist call lacks quote read permission | Add quote read permission to the AppKey |
| doctor shows no `FUTUSG` account | AppKey isn't linked to your SG trading account | Check the AppKey's account settings in the console |
| `Watchlist group 'All' not found` | Group names differ on your account | doctor lists your groups; copy one into `config.yaml` → `watchlist_groups` |
| moomoo `-11` / `-12011` | Rate limited (100 requests a minute per IP) | Retried automatically; a run uses about 5 requests |
| Gmail `Username and Password not accepted` | Normal password used, or 2-Step Verification off | Use the app password from B4 |
| Claude `404 model not found` | Model names changed | Update `models` in `config.yaml` |
| Claude error mentioning `web_search` | Tool version retired | Set `web_search_tool` in `config.yaml` to a newer version from the Claude docs |
| Email arrives late or not at all | The cron-job.org timer failed (e.g. its GitHub token expired) | Check the job history on cron-job.org (a 401 means make a new token). If nothing by 10:00, run **Actions → daily-brief → Run workflow** |
| No email and no failure | Spam folder | Mark it "Not spam" once |

If a run fails, you get a short "brief FAILED" email, and GitHub emails you about the failed workflow too.

## Where things are

| What | Where |
|---|---|
| The project | `C:\Users\<your-username>\market-brief` and your private GitHub repo |
| Project's Python packages | `market-brief\.venv` (not pushed to GitHub) |
| Every flag and its 30/90-day result | `data/ledger.csv` |
| Cost, tokens and searches per run | `data/runs.csv` |
| Each day's raw brief | `data/briefs/` |
| Settings (models, budget, watchlist groups) | `config.yaml` |
| Your reasons for owning each stock | `theses.yaml` |

To print the scorecard any time: `.venv\Scripts\python -m brief score`.

## Turning it off

**Actions → daily-brief → ⋯ → Disable workflow.** To fully revoke access, delete the AppKey in the moomoo
console, the API key in the Claude Console, and the app password in your Google Account.
