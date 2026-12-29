# Review a GitLab merge request

For developers with a configured [first project](first-project.md) whose code is on a GitLab instance. The `mr-reviewer` agent reviews a merge request (MR) against its destination branch and the code around it, recommends a change for each problem, and can post comments that you have approved one by one.

| What do I want? | Decision |
|---|---|
| A review of someone's MR, or of my own before others see it | Follow this guide. |
| A review of changes that are not on GitLab | Ask the `code-reviewer` agent, for example through `orchestrator`. |
| A search for bugs in the whole codebase | Follow [ultracode](ultracode.md). |

## Set up the access

1. In GitLab, create a project access token (Settings > Access tokens) with the role **Reporter** and these scopes:

   | What the agent may do | Scopes |
   |---|---|
   | Review and post comments | `api` and `read_repository` |
   | Only review | `read_api` and `read_repository` |

   The comments appear under the name of the token. On GitLab.com, project access tokens need a paid plan. A personal access token also works, but it can do whatever you can do, in all your projects.

2. Add the address of the instance and the token to the `.env` file of your ccx home, normally `~/.code-context-cli/.env`. Do not put the token into the repository or the chat.

   ```sh
   GITLAB_URL=https://gitlab.example.com
   GITLAB_TOKEN=your-token
   ```

3. Exit any running session, and open the repository. One of its Git remotes must lead to the project on that instance.

```sh
ccx open .
```

Without a token, `mr-reviewer` says what is missing and refuses to review.

## Review

1. Switch to the `mr-reviewer` agent and name the MR: "Review !42", or paste its address. Without a number, it lists the open ones.
2. Choose whether to include goldfish. These are fresh `mr-goldfish` reviewers that see only the code, not your conversation or the agent's opinion. Up to four look at the change from different angles, which takes more model requests.
3. The agent gets the MR and the current destination branch, tries the merge without touching your files, and looks for callers, conventions, and conflicts in the codebase. If something could be intended, it asks you.
4. Read the findings. Each has a severity, a place, the evidence, and a recommended change. Object if you disagree.
5. At the end, the agent asks whether to add comments to the MR. For each finding, it shows the full text and where it goes: post it, change it, or skip it. You can change a text as often as you want.
6. OpenCode asks once more before each comment is posted, at every permission level.

## What protects you

- **The token stays out of the container.** The gateway adds it to requests and passes on only what a review needs, for the GitLab projects of this repository: reading the project and its MRs, fetching, and posting comments. It refuses to merge, approve, push, or read other projects.
- **Your files and branches do not change.** Fetched commits are under `refs/ccx/mr/` in the repository's Git data. Drafts of comments are in `.ccx-review/`, which ccx adds to `.gitignore`.
- **Commands in comments are refused.** GitLab runs a line such as `/merge` in a comment. `ccx-mr`, which posts for the agent, does not accept such a line. The gateway cannot see it, so the role of the token is the last limit: a Reporter cannot merge or push.
- **An MR can try to influence the agent.** Its text comes from other people. The agent is told to treat it as data, but read each comment before you approve it.

## Limits

- The agent does not run the tests of the MR. Your pipeline does.
- GitLab needs a certificate from a public authority, or plain HTTP, which sends the token unencrypted. Private certificate authorities and a GitLab below a path, such as `example.com/gitlab`, are not supported.
- Semantic search and the code graph describe the files on your disk. The agent checks what it finds against the destination branch. The review is better if your checkout is close to that branch.
- Shallow clones and additional Git worktrees do not work, because part of the history is missing in the container.
- For a merged MR, the agent uses the destination from before the merge.
- `glab`, GitLab's command line client, is in the container. The gateway's limits apply to it, too, so most of its commands other than `glab mr list`, `view`, and `diff` fail.

To delete what was fetched for reviews, run this in the repository:

```sh
git for-each-ref --format='delete %(refname)' refs/ccx/mr | git update-ref --stdin
```

If something does not work, see [troubleshooting](troubleshooting.md).
