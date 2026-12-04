# v1.0.8 发布说明

日期：2026-11-30。

## 主要变化

- 修复 Windows 客户端连接 Ubuntu 时的密码保存时机。成功连接后，勾选“记住密码”的凭据会保存到当前 Windows 用户的加密存储，客户端重启后自动回填。
- 核对线上 Ubuntu 的 GDM 自动登录配置，运行工作台的 `xiao` 用户已启用自动登录。

## 验证

- Windows `Desktop.cs` 与 `PanelSsh.cs` 使用现有依赖编译通过。
- `git diff --check` 通过。
- 线上 Ubuntu 只读核对通过，GDM 自动登录已启用，核心服务均为 active/enabled。

## 升级说明

1. 安装 v1.0.8 Windows 操作端。
2. 首次连接 Ubuntu 时勾选“记住密码”并成功连接一次。
3. 后续重启客户端会自动回填匹配地址、用户名和端口的 SSH 密码。
