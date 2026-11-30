---
name: intelgraph
description: Answer questions about a feature, its Jira tickets, Confluence spec and code from the intelgraph knowledge graph instead of crawling files; draft Jira epics/stories and Confluence pages from code. Use when the user asks what a feature does, where it is implemented, what a change would break, how a page or ticket connects to code, or asks to write tickets or docs for existing code. Also /intelgraph to build or rebuild the graph.
---

# intelgraph

A graph over code, git history, Jira, Confluence, pull requests, CI builds and chat, served by the
`intelgraph` MCP server (local stdio, or a team's central server over HTTP).
Every edge is EXTRACTED (read from a source) or INFERRED (worked out, with a confidence and evidence).

To use a team's central server instead of a local graph:
`claude mcp add --transport http intelgraph https://<server>/mcp --header "Authorization: Bearer <token>"`

## Answering questions (cheapest first)
1. `list_features`, or `search` for the thing the user named.
2. `feature_card` for the feature: spec pages, tickets with status, files, entry points,
   dependencies and gaps in ~500 tokens. Answer from the card when it is enough.
3. `neighbours`, `path` or `impact` for structure questions; `owners` for who made or last changed anything (function, ticket, page, Databricks job) and who should review;
   `changes` for what moved recently or when one repo started depending on another;
   `stale_docs` for specs that no longer match their code.
4. `source` only for the specific node you must read. Do not open whole files when a card answers.

Say when an answer rests on an INFERRED link, and quote its confidence. `accuracy` gives the
measured figures; quote them instead of claiming the graph is right.

## Drafting tickets and pages from code
1. `draft_artifacts` for the feature. It returns an epic (if none exists), stories for files no
   existing ticket covers, and a Confluence page (if none exists), each with evidence ids.
2. Rewrite the drafts as clear prose. Keep the evidence ids.
3. Show the drafts to the user. To create them, call `propose_drafts`: they wait in the server's
   approval queue, and a person with the approve role publishes them (map: Drafts). Never create
   Jira issues or Confluence pages another way without the user's explicit approval.

## Improving accuracy
`review_queue` lists inferred links worth checking. Record a verdict with `record_verdict` only
when the user checked it or you verified it in the source.

## Building the graph (/intelgraph)
Run in the shell, then the MCP tools see the new graph:

```
intelgraph build --repo <path> [--repo <path>...] \
  [--jira-url https://<site>.atlassian.net --jql 'project = KEY' --space SPACEKEY] \
  [--jira-json issues.json --confluence-json pages.json] [--project-keys KEY1,KEY2]
```

Live Jira/Confluence needs ATLASSIAN_EMAIL and ATLASSIAN_API_TOKEN. Without Jira or Confluence,
build from code alone: features are derived from code and marked DRAFT.
