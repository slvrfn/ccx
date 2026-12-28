# Use OpenCode in your browser

OpenCode normally runs as a chat in your terminal. If you prefer a window with buttons, ccx can start OpenChamber instead: an open-source page in your browser that controls the same OpenCode. You see the changes of the agent as a diff, answer its questions with a click, and switch between chats in a list.

Only the window is different. The agent, its model, the context tools, the permissions and the closed environment are the same as in the terminal.

## Start it

```sh
ccx open . --ui openchamber
```

The first time, ccx builds another image, which takes longer. Then it prints an address and a password, and your terminal is free again:

```text
OpenChamber: http://127.0.0.1:3900
Password: ...
```

Open the address in your browser and enter the password. For your first chat, choose your project above the message box. OpenChamber remembers it.

Your choice is remembered for this project: from now on, `ccx open .` starts OpenChamber. To go back:

```sh
ccx open . --ui terminal
```

To use OpenChamber for all new projects, set `CCX_UI=openchamber` in `~/.code-context-cli/.env`.

## Stop it

Closing the browser tab does not stop anything. The agent keeps working, and you can open the address again. When you are done:

```sh
ccx close .
```

Your chats, your settings in OpenChamber and the index stay for the next time.

If you lost the address, run `ccx status .`. It shows the address and the file with the password.

## What is the same as in the terminal

- **The agent asks before risky steps.** The question appears as a card with "Deny", "Always" and "Allow once". OpenChamber can normally answer such questions by itself. ccx turned that off.
- **Agents keep their roles.** An agent that may not change files cannot do it here either.
- **The environment is closed.** OpenChamber runs inside the project's container. Its terminal, Git view and file editor see only your project and reach only approved internet hosts.
- **Only your computer can open the page,** and only with the password.

## What is different

- **You can act yourself.** The terminal, Git view and file editor in the page are yours, so the agent's permissions do not apply to them. Commit and push in your normal terminal, where your Git name and keys are.
- **Some features are off or cannot work.** ccx turns off remote access, workflows and signing in to other model providers. Signing in to GitHub, update checks, voice models and some fonts need internet hosts that are not approved.
- **Add agents in the project, not for the user.** ccx writes the user's OpenCode settings again at each open, so agents and settings that you save there are lost. For your own agents in all projects, see "Shared OpenCode agents" in the [reference](../reference.md).
- **Models with an unknown context size** are asked about only in the terminal. If your model's size is unknown, open the project once with `--ui terminal` and enter it there.

## If something does not work

- **The page does not open or shows an error:** run `ccx open .` again. It starts what is missing and keeps your chats.
- **"another program uses port 3900":** ccx uses the next free port and prints it. Each project has its own port. Set the first one with `CCX_UI_PORT`.
- **You are asked for the password again:** ccx started the container again, for example after a changed setting. Reload the page and log in.
- **OpenChamber does not start:** ccx prints the end of its log. The whole log is `~/.ccx/openchamber.log` in the container.

`ccx open . --no-interactive` prepares the project, but does not start OpenChamber.
