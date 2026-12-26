# Uninstalling the loom client

Reverts what `client/install.sh` did (DESIGN.md §4.1). Six steps. Do step 1d before step 2;
the order of the others does not matter.

> Every path below assumes the default installation (`LOOM_HOME=~/.loom`, settings in
> `~/.claude/settings.json`). If you installed with a different `LOOM_HOME`, substitute
> it below; if you installed for another Claude Code configuration directory
> (`claude_config_dir` in `config.json`), substitute it for `~/.claude`.

## 1. Remove the SessionEnd hook from `~/.claude/settings.json`

You have two equivalent options.

### Option A — restore from the backup (simplest if you just installed)

`install.sh` leaves a timestamped backup every time it modifies the file:

```bash
ls -t ~/.claude/settings.json.bak-* | head   # the newest one predates the loom install
cp "$(ls -t ~/.claude/settings.json.bak-* | head -1)" ~/.claude/settings.json
```

Be careful if you have changed other settings since installing loom: the backup is from
that moment and you would lose those changes. Use option B in that case.

### Option B — remove only the loom entry with jq (keeps everything else)

```bash
# Safety backup and surgical removal of the SessionEnd entries that point at loom.
cp ~/.claude/settings.json ~/.claude/settings.json.bak-uninstall-$(date +%s)
jq '
  if .hooks.SessionEnd then
    .hooks.SessionEnd |= map(
      .hooks |= map(select((.command // "") | contains("/.loom/hooks/sessionend.sh") | not))
    )
    # drop the SessionEnd groups left without any command hooks
    | .hooks.SessionEnd |= map(select((.hooks | length) > 0))
    | if (.hooks.SessionEnd | length) == 0 then del(.hooks.SessionEnd) else . end
  else . end
' ~/.claude/settings.json > ~/.claude/settings.json.tmp && mv ~/.claude/settings.json.tmp ~/.claude/settings.json
```

Check that it is still valid JSON: `jq empty ~/.claude/settings.json && echo OK`.

## 1b. Remove the loom block from `~/.claude/CLAUDE.md`

`install.sh` added one block between `<!-- loom:start -->` and `<!-- loom:end -->` (the
instruction that makes the agent run `loom check` at the start of a task) and backed the
file up as `CLAUDE.md.bak-<ts>` when it already existed. Delete just the block, keeping
everything else:

```bash
cp ~/.claude/CLAUDE.md ~/.claude/CLAUDE.md.bak-uninstall-$(date +%s)
awk '/^<!-- loom:start -->/{skip=1; next} /^<!-- loom:end -->/{skip=0; next} !skip' \
  ~/.claude/CLAUDE.md > ~/.claude/CLAUDE.md.tmp && mv ~/.claude/CLAUDE.md.tmp ~/.claude/CLAUDE.md
```

If the file held nothing but the block (install.sh created it), delete it instead.

## 1c. Remove the loom skills from `~/.claude/skills/`

```bash
rm -rf ~/.claude/skills/loom ~/.claude/skills/loom-register ~/.claude/skills/loom-feedback
```

Only if you ran `client/shared_skills.py install` (Codex, Antigravity CLI), also run this
from your checkout of the repository:

```bash
python3 client/shared_skills.py remove
```

It deletes `loom` and `loom-feedback` from `~/.agents/skills/` and leaves that directory. If
you edited one of them, it deletes neither and names it: delete them yourself.

## 1d. Remove the scheduled job

From your checkout of the repository:

```bash
bash client/install.sh --uninstall-trigger
```

If you installed with a different `LOOM_HOME`, put it before the command:
`LOOM_HOME=<dir> bash client/install.sh --uninstall-trigger`. Without it the job is removed
too, but the copy of your crontab goes to `~/.loom/backup/`, which step 2 then does not delete.

It removes the systemd user timer and the crontab block tagged `# loom-process`, whichever
this machine has, and keeps every other crontab entry. Without this step the scheduler still
starts `~/.loom/venv/bin/loom` every 15 minutes after step 2 has deleted it. Before it changes
a crontab it saves a copy in `~/.loom/backup/`, or in `<dir>/backup/` when you put
`LOOM_HOME=<dir>` before the command. So if you run it after step 2, that directory is there
again: delete it. If the checkout is gone, `docs/RUNBOOK.md` has the commands to do it by hand.

## 2. Delete the local state

```bash
rm -rf ~/.loom
```

This removes everything the client keeps on this machine:

- `config.json`, which holds **your token**. Deleting the file does not revoke the token on
  the server.
- **Session content**: `undelivered/` (summaries not uploaded yet), `quarantine/` (entries
  stopped by the secret scan, with the secret in them) and, when a client plugin is
  installed, `plugins_spool/` (entries, with their extracts, that the plugins have still to
  process).
- `queue/` and `failed/` (markers), `state.json` (the pointer), `projects_local.json` (which
  projects you enabled here) and `projects_cache.json` (the registration cache).
- `state.json.corrupt-<n>`, if `state.json` could not be read once: the copy set aside, which
  holds the paths of your transcripts.
- Temporary files, if a process was killed while it wrote one of the files above. In
  `~/.loom` itself: `.loom-*.tmp`, `config.json.tmp`, `.config.json.*` (these two hold **your
  token**), `.projects_local.json.*` and `.auth_rejected.json.*`. In `queue/`: `.loom-*.tmp`
  and `<session>.json.tmp`. In `undelivered/` and `quarantine/`: `.loom-*.tmp`, and in
  `plugins_spool/`: `.*.tmp` (**session content**). In `bin/`: `gitleaks.tmp`.
- `curation_state.json`, if you ran `loom curate`: its progress, and the links it has still
  to post, each with its one-line reason.
- Records of the last passes: `sweep_last_run.json`, `coverage_cache.json`, `attention.json`,
  `auth_rejected.json` and `scanner_paused.json`; and `log/`.
- The lock files `lock`, `curate.lock` and `plugins.lock`.
- What the installer put there: `venv/`, `bin/` (gitleaks), `prompts/`, `hooks/` and
  `backup/` (copies of your previous crontab).

It does not affect your Claude Code transcripts (`~/.claude/projects/`) nor the data already
uploaded to the central server.

## 3. The venv

The venv lives inside `~/.loom/venv`, so the `rm -rf ~/.loom` from step 2 already removes
it completely — nothing is installed system-wide or in your global Python (the install was
editable inside the venv). If you only want to recreate the venv without uninstalling
everything, delete `~/.loom/venv` and run `install.sh` again.

## Verification

```bash
jq '.hooks.SessionEnd' ~/.claude/settings.json   # must not list any .../.loom/hooks/sessionend.sh path
crontab -l 2>/dev/null | grep -F '# loom-process' || echo "no loom entry in the crontab"
test -d ~/.loom && echo "~/.loom still present" || echo "~/.loom removed"
```
