// Embedded in extension.js by install.py. The manual command stays upstream.
async function restoreMissing(config, vscode, resolveTerminalCwd, delay) {
    const folders = vscode.workspace.workspaceFolders?.map(folder => ({
        name: folder.name,
        fsPath: folder.uri.fsPath,
    }));
    const windows = config.terminalWindows.map(window => ({
        cwd: resolveTerminalCwd(window.cwd, folders),
        splits: window.splitTerminals || [],
    }));
    const pause = config.artificialDelayMilliseconds ?? 300;
    const used = new Set();
    const pending = [];

    const remaining = windows.flatMap(({ cwd, splits }) => splits.map(split => ({ cwd, split })));
    await delay(pause);
    for (const { cwd, splits } of windows) {
        let parent;
        for (const split of splits) {
            // Recompute after each delay. Reserve exact matches before consuming
            // terminals whose original directory is unknown.
            const existing = matchNext(remaining, vscode.window.terminals, used);
            remaining.shift();
            if (existing) {
                used.add(existing);
                parent ??= existing;
                continue;
            }

            const options = { name: split.name, cwd };
            if (parent) {
                options.location = { parentTerminal: parent };
            }
            const terminal = vscode.window.createTerminal(options);
            used.add(terminal);
            parent ??= terminal;
            terminal.show();
            pending.push({ terminal, split });
            await delay(pause);
        }
    }

    // Only the handles returned by createTerminal may receive startup commands.
    for (const { terminal, split } of pending) {
        if (terminal.exitStatus) {
            continue;
        }
        const run = split.shouldRunCommands ?? true;
        for (const command of split.commands || []) {
            terminal.sendText(run ? command : command + ";", run);
        }
    }
}

function matchNext(remaining, terminals, used) {
    const available = terminals.filter(terminal => !terminal.exitStatus && !used.has(terminal));
    const matches = new Map();
    function assign(compatible) {
        for (const entry of remaining) {
            if (matches.has(entry)) {
                continue;
            }
            const index = available.findIndex(terminal => {
                const original = terminal.creationOptions;
                const name = entry.split.name;
                const sameName = name
                    ? terminal.name === name || original?.name === name
                    : !original?.name;
                const directory = original?.cwd?.fsPath ?? original?.cwd;
                return sameName && compatible(entry.cwd, directory);
            });
            if (index >= 0) {
                matches.set(entry, available.splice(index, 1)[0]);
            }
        }
    }
    assign((cwd, directory) => cwd && directory === cwd);
    assign((cwd, directory) => cwd && !directory);
    assign(cwd => !cwd);
    return matches.get(remaining[0]);
}
