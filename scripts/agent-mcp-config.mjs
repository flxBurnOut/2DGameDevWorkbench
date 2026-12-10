#!/usr/bin/env node
// Local, project-scoped configuration. Never read, merge or overwrite a host's other servers.
import { mkdir, realpath, writeFile } from 'node:fs/promises';
import path from 'node:path';
import { fileURLToPath, pathToFileURL } from 'node:url';

const repository = fileURLToPath(new URL('../', import.meta.url));
const name = '2d-game-workbench';

export function projectConfig(host, root = repository) {
  if (!['codex', 'antigravity', 'opencode'].includes(host))
    throw new Error(
      'Usage: npm run mcp:config -- <codex|antigravity|opencode> [--write]',
    );
  const cwd = path.resolve(root);
  const scriptPath = path.join(cwd, 'scripts', 'workbench-mcp.mjs');
  const server = {
    command: process.execPath,
    args: [scriptPath],
    cwd,
    env: { FORGE_MCP_HOST: host },
  };
  // Event processing can wait 360 seconds for the local Python service.
  const timeout = 420;
  if (host === 'opencode') {
    const settings = {
      $schema: 'https://opencode.ai/config.json',
      mcp: {
        servers: {
          [name]: {
            type: 'local',
            command: [process.execPath, scriptPath],
            cwd,
            protocol: 'legacy',
            timeout: {
              startup: 30_000,
              execution: timeout * 1000,
            },
            environment: { FORGE_MCP_HOST: host },
          },
        },
      },
    };
    return {
      file: '.opencode/opencode.json',
      text: JSON.stringify(settings, null, 2) + '\n',
    };
  }
  if (host === 'antigravity') {
    const settings = {
      mcpServers: { [name]: { ...server, timeoutSeconds: timeout } },
    };
    return {
      file: '.agents/mcp_config.json',
      text: JSON.stringify(settings, null, 2) + '\n',
    };
  }
  const table = `mcp_servers."${name}"`;
  const text = [
    `[${table}]`,
    `command = ${JSON.stringify(server.command)}`,
    `args = ${JSON.stringify(server.args)}`,
    `cwd = ${JSON.stringify(cwd)}`,
    'startup_timeout_sec = 30',
    `tool_timeout_sec = ${timeout}`,
    '',
    `[${table}.env]`,
    `FORGE_MCP_HOST = "${host}"`,
    '',
  ].join('\n');
  return { file: '.codex/config.toml', text };
}

export async function installConfig(host, root = repository) {
  const { file, text } = projectConfig(host, root);
  const target = path.resolve(root, file);
  const dir = path.dirname(target);
  await mkdir(dir, { recursive: true });
  if (
    (await realpath(dir)) !==
    path.join(await realpath(root), path.basename(dir))
  )
    throw new Error(
      'Refusing to write through a redirected configuration directory.',
    );
  try {
    await writeFile(target, text, { flag: 'wx', mode: 0o600 });
  } catch (error) {
    if (error.code !== 'EEXIST') throw error;
    throw new Error(
      `${file} 已存在，未改动。用 npm run mcp:config -- ${host} 查看需合并的 Forge 配置。`,
    );
  }
  return file;
}

if (
  process.argv[1] &&
  import.meta.url === pathToFileURL(process.argv[1]).href
) {
  try {
    const [host, ...args] = process.argv.slice(2);
    if (!args.length) process.stdout.write(projectConfig(host).text);
    else if (args.length === 1 && args[0] === '--write')
      console.log(
        `已创建 ${await installConfig(host)}，请在宿主中检查并重新连接 Forge。`,
      );
    else throw new Error('Only --write is supported.');
  } catch (error) {
    console.error(error.message);
    process.exitCode = 1;
  }
}
