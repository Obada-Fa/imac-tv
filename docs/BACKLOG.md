# Backlog of the TV app

| # | Item | Status | Size |
|---|------|--------|------|
| T1 | **The TV always has the newest games from Nexus Play, by itself** (owner, 24 December 2026) | built, first run on GitHub still to check | L |
| T2 | Ghost House (by Shero) on the TV | in the package here; reaches the TV with **Update now** | S |
| T3 | One console: Tower Tumble starts from Nexus Play, with one tile on the TV | done | M |
| T4 | One console: the TV's own Snake is gone, "Games" opens Nexus Play (which has Snake of its own) | done | S |

## T1: games update themselves

**Built (24 December 2026):** a GitHub Actions workflow here keeps `tvapp/games/nexus-play/` level with `main` of Nexus
Play: it tests, builds and commits the package (see "Nexus Play updates" in the README). Nobody packs it by hand. The TV
gets it through its own update check, with the usual click on **Update now**.

**Still open:**
- Updating games on the TV without that click (releases with a checksum, switching only when no game runs, going back to
  the last version that worked) was not built.
- Whoever can push to Nexus Play's `main` decides what the next package holds, so `main` needs protection.
- Tower Tumble comes from another repository that isn't on GitHub yet, so it is not covered.
