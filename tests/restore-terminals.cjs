const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const source = fs.readFileSync(require.resolve("../scripts/patches/restore-terminals.js"), "utf8");
const restore = vm.runInNewContext(source + "\nrestoreMissing");

async function checkStartup() {
    const terminals = [
        { name: "zsh" },
        { name: "Agent", exitStatus: { code: 0 } },
        { name: "Agent", creationOptions: { cwd: "other" } },
    ];
    const sent = [];
    const created = [];
    const vscode = {
        workspace: {},
        window: {
            terminals,
            createTerminal(options) {
                const terminal = {
                    name: options.name,
                    creationOptions: options,
                    show() {},
                    sendText(command, run) {
                        sent.push([command, run]);
                    },
                };
                created.push(terminal);
                terminals.push(terminal);
                return terminal;
            },
        },
    };
    const early = { name: "Agent" };
    const late = { name: "Agent", creationOptions: { cwd: { fsPath: "project" } } };
    let calls = 0;
    async function delay(ms) {
        assert.equal(ms, 5000);
        if (++calls === 1) terminals.push(early);
        if (calls === 2) terminals.push(late);
    }
    const config = {
        artificialDelayMilliseconds: 5000,
        terminalWindows: [
            {
                cwd: "project",
                splitTerminals: [
                    { name: "Agent", commands: ["existing"] },
                    { name: "Development", commands: ["start"] },
                    { name: "Agent", commands: ["late"] },
                ],
            },
            {
                cwd: "project",
                splitTerminals: [{ name: "Agent", commands: ["preview"], shouldRunCommands: false }],
            },
        ],
    };
    const run = () => restore(config, vscode, cwd => cwd, delay);
    await run();
    await run();
    assert.deepEqual(created.map(t => t.name), ["Development", "Agent"]);
    assert.equal(created[0].creationOptions.location.parentTerminal, early);
    assert.equal(created[1].creationOptions.cwd, "project");
    assert.deepEqual(sent, [["start", true], ["preview;", false]]);
}

async function checkDirectoryPriority() {
    for (const directories of [["A", "B"], ["B", "A"], [undefined, "A"]]) {
        const terminals = [
            { name: "Agent", creationOptions: { cwd: "A" } },
            { name: "Agent", creationOptions: { cwd: directories[0] ? undefined : "B" } },
        ];
        for (const order of [terminals, [...terminals].reverse()]) {
            const config = {
                terminalWindows: directories.map(cwd => ({
                    cwd,
                    splitTerminals: [{ name: "Agent", commands: ["must not run"] }],
                })),
            };
            const vscode = {
                workspace: {},
                window: {
                    terminals: order,
                    createTerminal: () => assert.fail("duplicate terminal"),
                },
            };
            await restore(config, vscode, cwd => cwd, async () => {});
        }
    }
}

Promise.all([checkStartup(), checkDirectoryPriority()]).catch(error => {
    console.error(error);
    process.exitCode = 1;
});
