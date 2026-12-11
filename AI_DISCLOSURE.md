---
tools-used:
  - OpenCode
models-used:
  - claude-fable-5-1
  - claude-fable-5-2
  - claude-opus-5-5
  - claude-sonnet-5-5
  - gpt-6-astra
providers:
  - Anthropic
  - OpenAI
scope:
  human-authored: >
    The design (the planning notes of November 2026), the decisions recorded
    in the module docstrings, and the review of every commit before it is
    pushed.
  ai-assisted: >
    The code, tests and documentation were generated with OpenCode from the
    design and reviewed by a person. Each commit names its models in an
    `Assisted-by` trailer.
last-updated: 2026-12-12
---

# AI Disclosure

This file describes how AI tools are used in this repository. It is provided
for transparency in accordance with the
[BNL AI Policy](https://intranet.bnl.gov/itd/ai-policy.php) Transparency
principle and the BNL Generative AI Usage Guidelines.

## Disclosure levels

This repository uses the vocabulary of the
[W3C AI Content Disclosure Community
Group](https://www.w3.org/community/ai-content-disclosure/)
(a community-group effort, not a ratified W3C standard):

| Level | Meaning |
| --- | --- |
| `none` | No AI tools were used. |
| `ai-assisted` | AI contributed, but a human authored and reviewed. |
| `ai-generated` | AI generated the content; a human reviewed it. |

The code in this repository is `ai-generated`: written with OpenCode from a
human design, and reviewed, tested and accepted by a person before merging.
The front matter above lists the tools and models used.
