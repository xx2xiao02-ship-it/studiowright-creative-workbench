const { readFileSync } = require('node:fs');
const { test } = require('node:test');
const assert = require('node:assert/strict');

const desktop = readFileSync('packaging/windows/client/Desktop.cs', 'utf8');
const setup = readFileSync('packaging/windows/client/Setup.cs', 'utf8');

test('desktop client exposes a controlled exit event for upgrades', () => {
  assert.match(desktop, /ExitEventName\s*=\s*@"Local\\StudioWrightDesktop\.Exit"/);
  assert.match(desktop, /WaitHandle\.WaitAny/);
  assert.match(desktop, /RequestExit/);
  assert.match(desktop, /exiting\s*=\s*true/);
});

test('installer shuts down the exact old client and protects replacement', () => {
  assert.match(setup, /StopRunningClient/);
  assert.match(setup, /EventWaitHandle\.OpenExisting\(ExitEventName\)/);
  assert.match(setup, /Process\.GetProcessesByName\("StudioWright"\)/);
  assert.match(setup, /taskkill/);
  assert.match(setup, /\/T \/F/);
  assert.match(setup, /app-upgrade-backup-/);
  assert.match(setup, /MoveDirectoryWithRetry\(AppDir, backup\)/);
  assert.match(setup, /MoveDirectoryWithRetry\(backup, AppDir\)/);
  assert.match(setup, /Directory\.Move\(source, destination\)/);
  assert.match(setup, /MoveFileEx\(backup, null, MoveFileDelayUntilReboot\)/);
});

test('Ubuntu credentials are encrypted per Windows user and can be cleared', () => {
  assert.match(desktop, /ProtectedData\.Protect/);
  assert.match(desktop, /DataProtectionScope\.CurrentUser/);
  assert.match(desktop, /ubuntu-credentials\.json/);
  assert.match(desktop, /记住密码/);
  assert.match(desktop, /清除已保存密码/);
  assert.match(desktop, /CredentialStore\.Save/);
  assert.match(desktop, /CredentialStore\.Clear/);
});

test('connection dialog only reuses a saved password for its matching endpoint', () => {
  assert.match(desktop, /CredentialStore\.Matches/);
  assert.match(desktop, /仅用于匹配的 Ubuntu 地址/);
  assert.match(desktop, /passwordLoadedForEndpoint/);
});
