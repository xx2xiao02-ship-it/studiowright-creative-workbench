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
  assert.match(setup, /Directory\.Move\(AppDir, backup\)/);
  assert.match(setup, /Directory\.Move\(backup, AppDir\)/);
});
