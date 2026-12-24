# Backlog of the TV app

| # | Item | Status | Size |
|---|------|--------|------|
| T1 | **The TV always has the newest games from Nexus Play, by itself** (owner, 24 December 2026) | to plan, high priority | L |
| T2 | Ghost House (by Shero) on the TV | comes with the next Nexus Play package | S |

## T1: games update themselves

**Now:** a game is a fixed copy in `tvapp/games/<id>/`. A new version of Nexus Play reaches the TV only after somebody
builds the package, commits it here, pushes, and somebody clicks **Update now** on the TV.

**Wanted:** what is on `main` of Nexus Play is on the TV soon after, without anybody packing or clicking.

**Idea to work out (nothing decided yet):**
1. When Nexus Play's `main` changes, GitHub runs all its tests and builds the TV package. Only if everything passes,
   it is published as a release with a checksum.
2. The TV looks for a new release at startup and every 30 minutes, as it does for its own updates. It downloads it next to
   the running version and checks the checksum.
3. It switches only when no game is running, and starts the new version once to see that it answers. If not, it goes back
   to the last version that worked and says so on the TV.
4. The copy in this repository stays as the version for a new installation or without internet.

**To decide or watch:**
- Whoever can push to Nexus Play's `main` then puts code on the TV without a click. So `main` needs protection: only
  changes whose tests passed.
- The TV app's own updates keep their click; only games update by themselves.
- Settings, own songs and scores have to survive an update.
- Tower Tumble comes from another repository that isn't on GitHub yet, so it needs that first.
