# Contributing

The project is between design and build. The requirements are fixed in [framework v1.0](docs/framework.md), and the build plan is in [ROADMAP.md](ROADMAP.md).

## The most useful contributions right now

- **Critique the framework.** Open a "Framework critique" issue for anything you wouldn't approve, with the section number.
- **Do the R1 walkthrough.** Follow [docs/walkthrough.md](docs/walkthrough.md) to write a routing policy for a case of your own from the docs alone, then report on a "Walkthrough volunteer" issue. What you find decides whether R1 is released.

## Pull requests

- Open an issue first for anything beyond a typo, so the change can be agreed before you write it.
- Keep one logical change per pull request.
- Reference the framework requirement IDs the change covers. Once the requirements register exists, test names carry those IDs too.
- A change to a requirement needs an ADR in `docs/adr/` and a framework version bump. Code that departs from the framework without one won't be merged.
- CI must pass. Pull requests are merged with "Rebase and merge", so history stays linear.
- Documentation is plain ASCII. CI rejects other characters, including typographic dashes.

## Commits and AI assistance

Write commit messages that say what changed and why. If an AI tool helped write a change, say so with a trailer, for example `Assisted-by: <tool and model>`. You remain responsible for every line you submit.

## Development setup

Setup instructions arrive with batch 1, when the first code lands. Tests will make no network calls.

## Conduct

Everyone taking part follows the [code of conduct](CODE_OF_CONDUCT.md).
