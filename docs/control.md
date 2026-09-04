# The kill switch

dev-proxy reads one tracked file, `control.json`, from `origin/main`. It is the
only remote control the tool has.

## Why it rides git

`proxyctl` already runs a `git fetch` once a day for the update nudge. Reading
the switch from the same place buys four things:

1. No new endpoint, and no new network egress.
2. Nothing to flood. A public HTTP endpoint can be taken down. A git ref cannot.
3. It reaches every clone, including a user who never signed in.
4. It shares no failure domain with any other service, so it never fails at
   the same time as anything else.

Flipping the switch is one commit to `main`.

## The document

```json
{
  "enabled": true,
  "kill": "drain",
  "reason": "",
  "contact": "jishnu.goyal@sharechat.co",
  "min_version": "",
  "notice": ""
}
```

| Key | Meaning |
|---|---|
| `enabled` | `false` turns dev-proxy off. |
| `kill` | `drain` blocks a new session. `now` also stops a running one. Anything else counts as `now`. |
| `reason` | One line. Every refusal prints it. |
| `contact` | Who to ask. Every refusal prints it. |
| `min_version` | A commit sha on `main`. A clone on `main` that lacks it must update first. |
| `notice` | A line that `proxyctl status` prints. It blocks nothing. |

Run `proxyctl control` before you commit. It reads the copy in your clone and
names a typo: an unknown `kill` value, a `min_version` that is not a sha, or a
key this version does not know.

## Turn dev-proxy off

1. Edit `control.json` on `main`.
2. Set `"enabled": false` and write a `reason`.
3. Run `proxyctl control` to check the file.
4. Commit and push.

Every install picks it up within 15 minutes of its next `proxyctl` command.

## Turn it back on

1. Set `"enabled": true`.
2. Commit and push.

The same 15 minutes apply. A refused user can run `proxyctl control refresh`
to fetch the switch at once. That command is never blocked, and it is not a
retry.

## drain and now

`drain` is the default, and it is the safe one.

`drain` blocks `start`, `setup`, and `restart`. A session that already runs
keeps its rules and finishes normally.

`now` also reaches a running proxy:

- A request that a rule would have changed answers `503`, with the reason in
  the body. That covers `map_local`, `map_remote`, `block`, and every action
  that rewrites the request: a header, a body, a JSON field. The flow is tagged
  `<rule>:killed`.
- A rule with response-side actions only is skipped. The origin already
  answered the real request, so nothing moves. The flow is tagged
  `<rule>:killed_skip`.
- A request that no rule touches passes through. dev-proxy was never changing
  it.

`now` never lets a changed request through unchanged. That rule exists for one
reason. An engineer may run `map_remote` to point a write endpoint at staging,
or a `json_patch` that zeroes an amount before it leaves the phone. Passing that
request through would send the real payload to the real target, with real
credentials. A kill must never move traffic.

A typo in `kill` counts as `now`. The file is hand-edited under pressure, and a
typo must fail towards refusing, never towards passing through.

## What a kill never blocks

A user must always be able to tear down what they started, read what they
captured, and recover:

`stop`, `device off`, `update`, `control`, `status`, `cert`, `flows`, `show`,
`body`, `paths`, `har`, `tail`, `clear`, `web off`, `rules clear`, `rules rm`,
`rules disable`, `rules capture`.

`update` is never blocked. It is the recovery path for a bad version.

## How an install reads it

1. Every `proxyctl` command spawns a detached child, at most once every 15
   minutes. The command itself never waits on the network.
2. The child fetches `main` into a private ref, `refs/dev-proxy/control`. It
   never touches `origin/main`, so it never contends with `proxyctl update`
   for the same lock.
3. The child caches the document in `var/control_check.json`, with the time
   of the last fetch that succeeded.
4. Every command decides from that cache, and writes or removes `var/killed`
   to match. The addon and the dashboard read that marker. The marker follows
   the verdict, never the fetch outcome, so an expired block clears on the
   next command even with the network gone.

A refused command also refreshes before it exits, at most once every 30
seconds. `proxyctl control refresh` fetches inline and waits, on purpose.

## It fails open, always

| Failure | What happens |
|---|---|
| No network | The cache decides. A missing cache allows. |
| `git fetch` fails or times out | The cache decides. The fetch clock does not move. |
| No `.git` directory | Allowed. |
| `control.json` missing from the repo | Allowed. |
| Invalid JSON | Allowed, and noted in `var/beacon.log`. |
| A cached "off" older than 7 days | Allowed. The marker is removed, and the addon ignores an old one on its own. |

A cached "off" that never expires is the opposite of fail-open. The 7-day
expiry is the last line of defence against an abandoned repo. It counts from
the last fetch that succeeded, and a fetch that fails does not reset it.

## The override

```bash
DEVPROXY_KILL_OVERRIDE=1 proxyctl start
```

Every refusal prints this. It is deliberate: a switch that a person cannot
escape is a switch that can stop twenty engineers by accident at 11 p.m.

The override is for a person. An agent must never set it, and the skill says
so. Every use is recorded in `var/override.log`, and `proxyctl status` says
when it is active.

It reaches the running proxy through `var/kill_override`, which the overridden
start writes and the next normal start removes. The marker itself stays, so
the dashboard still shows the switch.

## The version floor

`min_version` asks a clone to update. It never stops a running session: the
marker it writes carries `kill: drain` and `why: stale`, whatever `kill` says.

Only a clone on the shipped line is judged. A clone whose branch has commits
that `main` lacks is never judged, because it may hold newer code than the
floor, and the fix the refusal names cannot run there. A sha that git cannot
place allows.

## How long a running proxy takes to notice

A running proxy learns about a `now` kill only when its install has run both
`proxyctl update` and `proxyctl restart` since the switch shipped. Until then
the switch blocks new sessions only. `proxyctl update` already warns that a
running proxy holds the old addon code.

Say this before you tell anyone the switch exists.

## Files

| Path | What it holds |
|---|---|
| `control.json` | The switch, tracked on `main` |
| `var/control_check.json` | The fetched copy, and the two clocks |
| `var/killed` | The verdict, for the addon and the dashboard |
| `var/kill_override` | Present while an overridden session runs |
| `var/beacon.log` | What the detached fetch did |
| `var/override.log` | One line per override |
