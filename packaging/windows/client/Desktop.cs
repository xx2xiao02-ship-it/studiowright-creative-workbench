using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.Drawing;
using System.IO;
using System.Linq;
using System.Net;
using System.Net.NetworkInformation;
using System.Net.Sockets;
using System.Reflection;
using System.Security.Cryptography;
using System.Text;
using System.Text.RegularExpressions;
using System.Threading;
using System.Threading.Tasks;
using System.Web.Script.Serialization;
using System.Windows.Forms;
using Microsoft.Web.WebView2.Core;
using Microsoft.Web.WebView2.WinForms;

namespace StudioWrightDesktop
{
    static class Program
    {
        public static readonly string AppDir = Path.GetDirectoryName(Application.ExecutablePath);
        public static readonly string DataDir = Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData), "StudioWrightDesktop");
        public static readonly string ProfileDir = Path.Combine(DataDir, "WebView2");
        public const int DiscoveryPort = 18925;
        public const string Workbench = "http://127.0.0.1:18920/";
        public const string InstanceMutexName = @"Local\StudioWrightDesktop.Instance";
        public const string ShowEventName = @"Local\StudioWrightDesktop.Show";
        public const string ExitEventName = @"Local\StudioWrightDesktop.Exit";

        public static string VersionLabel()
        {
            var version = (AssemblyInformationalVersionAttribute)Attribute.GetCustomAttribute(
                typeof(Program).Assembly, typeof(AssemblyInformationalVersionAttribute));
            return version == null || String.IsNullOrEmpty(version.InformationalVersion)
                ? "" : " · " + version.InformationalVersion;
        }

        public static Icon BrandIcon(int size)
        {
            using (var stream = typeof(Program).Assembly.GetManifestResourceStream("StudioWright.AppIcon.ico"))
            {
                if (stream == null) throw new InvalidOperationException("算力中心图标资源缺失。");
                using (var icon = new Icon(stream, size, size)) return (Icon)icon.Clone();
            }
        }

        [STAThread]
        static void Main(string[] args)
        {
            if (args.Length == 1 && args[0] == "--self-check")
            {
                Environment.Exit(SelfCheck() ? 0 : 1); return;
            }
            if (args.Length == 1 && args[0] == "--discovery-check")
            {
                try { Environment.Exit(Discovery.Scan().Count > 0 ? 0 : 1); }
                catch { Environment.Exit(1); }
                return;
            }
            bool created;
            using (var mutex = new Mutex(true, InstanceMutexName, out created))
            {
                if (!created)
                {
                    try { using (var existing = EventWaitHandle.OpenExisting(ShowEventName)) existing.Set(); }
                    catch (WaitHandleCannotBeOpenedException) { }
                    return;
                }
                using (var show = new EventWaitHandle(false, EventResetMode.AutoReset, ShowEventName))
                using (var exit = new EventWaitHandle(false, EventResetMode.AutoReset, ExitEventName))
                {
                    Application.EnableVisualStyles();
                    Application.SetCompatibleTextRenderingDefault(false);
                    var window = new DesktopWindow();
                    var listener = new Thread(delegate() {
                        var handles = new WaitHandle[] { show, exit };
                        while (true)
                        {
                            var signaled = WaitHandle.WaitAny(handles);
                            if (window.IsDisposed) return;
                            try {
                                Action action = signaled == 1 ? new Action(window.RequestExit) : new Action(window.RestoreWindow);
                                window.BeginInvoke(action);
                            } catch (InvalidOperationException) { return; }
                            if (signaled == 1) return;
                        }
                    });
                    listener.IsBackground = true; listener.Start();
                    Application.Run(window);
                    show.Set();
                }
            }
        }

        static bool SelfCheck()
        {
            using (var icon = BrandIcon(16))
            {
              return icon.Width == 16 && icon.Height == 16 &&
                   File.Exists(Path.Combine(AppDir, "Microsoft.Web.WebView2.Core.dll")) &&
                   File.Exists(Path.Combine(AppDir, "Microsoft.Web.WebView2.WinForms.dll")) &&
                   File.Exists(Path.Combine(AppDir, "WebView2Loader.dll")) &&
                   Discovery.IsPrivate(IPAddress.Parse("192.168.1.5")) &&
                   !Discovery.IsPrivate(IPAddress.Parse("8.8.8.8"));
            }
        }
    }

    sealed class Offer
    {
        public string Address;
        public string Host;
        public string User;
        public int SshPort;
        public override string ToString() { return Host + "（" + Address + "）"; }
    }

    static class Discovery
    {
        static readonly byte[] Probe = Encoding.ASCII.GetBytes("STUDIOWRIGHT_DISCOVER_V1\n");

        public static bool IsPrivate(IPAddress ip)
        {
            byte[] b = ip.GetAddressBytes();
            return b.Length == 4 && (b[0] == 10 || (b[0] == 172 && b[1] >= 16 && b[1] <= 31) ||
                (b[0] == 192 && b[1] == 168) || (b[0] == 169 && b[1] == 254));
        }

        static Offer Parse(byte[] packet, IPEndPoint peer)
        {
            if (packet.Length > 1024 || !IsPrivate(peer.Address) || peer.Port != Program.DiscoveryPort) return null;
            try
            {
                var data = new JavaScriptSerializer().DeserializeObject(Encoding.UTF8.GetString(packet)) as Dictionary<string, object>;
                if (data == null || !data.ContainsKey("product") || Convert.ToString(data["product"]) != "StudioWright" ||
                    !data.ContainsKey("protocol") || Convert.ToInt32(data["protocol"]) != 1 ||
                    !data.ContainsKey("workbench_port") || Convert.ToInt32(data["workbench_port"]) != 18920) return null;
                string host = Convert.ToString(data["host"]), user = Convert.ToString(data["user"]);
                int port = Convert.ToInt32(data["ssh_port"]);
                if (!Regex.IsMatch(host, @"^[A-Za-z0-9][A-Za-z0-9.-]{0,252}$") ||
                    !Regex.IsMatch(user, @"^[A-Za-z_][A-Za-z0-9_-]{0,63}$") || port < 1 || port > 65535) return null;
                return new Offer { Address = peer.Address.ToString(), Host = host, User = user, SshPort = port };
            }
            catch { return null; }
        }

        public static List<Offer> Scan()
        {
            var sockets = new List<UdpClient>();
            var found = new Dictionary<string, Offer>();
            try
            {
                foreach (var nic in NetworkInterface.GetAllNetworkInterfaces())
                {
                    if (nic.OperationalStatus != OperationalStatus.Up || nic.NetworkInterfaceType == NetworkInterfaceType.Loopback ||
                        nic.NetworkInterfaceType == NetworkInterfaceType.Tunnel) continue;
                    IPInterfaceProperties properties;
                    try { properties=nic.GetIPProperties(); } catch (NetworkInformationException) { continue; }
                    foreach (var address in properties.UnicastAddresses)
                    {
                        if (address.Address.AddressFamily != AddressFamily.InterNetwork || !IsPrivate(address.Address)) continue;
                        try
                        {
                            if (address.IPv4Mask==null) continue;
                            byte[] ip = address.Address.GetAddressBytes(), mask = address.IPv4Mask.GetAddressBytes(), broadcast = new byte[4];
                            if (mask[0] == 255 && mask[1] == 255 && mask[2] == 255 && mask[3] >= 254) continue;
                            for (int i = 0; i < 4; i++) broadcast[i] = (byte)(ip[i] | (byte)~mask[i]);
                            var udp = new UdpClient(new IPEndPoint(address.Address, 0));
                            udp.EnableBroadcast = true;
                            udp.Send(Probe, Probe.Length, new IPEndPoint(new IPAddress(broadcast), Program.DiscoveryPort));
                            sockets.Add(udp);
                        }
                        catch (SocketException) { }
                        catch (NotSupportedException) { }
                    }
                }
                var end = DateTime.UtcNow.AddSeconds(3);
                while (DateTime.UtcNow < end)
                {
                    bool pending = false;
                    foreach (var udp in sockets)
                    {
                        while (udp.Available > 0)
                        {
                            pending = true;
                            var peer = new IPEndPoint(IPAddress.Any, 0);
                            byte[] bytes = udp.Receive(ref peer);
                            Offer offer = Parse(bytes, peer);
                            if (offer != null) found[offer.Address + ":" + offer.SshPort] = offer;
                        }
                    }
                    if (!pending) Thread.Sleep(35);
                }
            }
            finally { foreach (var socket in sockets) socket.Close(); }
            return found.Values.OrderBy(x => x.Host).ThenBy(x => x.Address).ToList();
        }
    }

    static class Connection
    {
        public static bool PortOpen(int port)
        {
            try { using (var client = new TcpClient()) { var a = client.BeginConnect("127.0.0.1", port, null, null);
                bool ok = a.AsyncWaitHandle.WaitOne(300); if (ok) client.EndConnect(a); return ok; } }
            catch { return false; }
        }

        public static bool Health(int port, string path, string marker)
        {
            try {
                var request = (HttpWebRequest)WebRequest.Create("http://127.0.0.1:" + port + path);
                request.Proxy = null; request.Timeout = 1800;
                using (var response = request.GetResponse())
                using (var reader = new StreamReader(response.GetResponseStream()))
                {
                    var content = new JavaScriptSerializer().DeserializeObject(reader.ReadToEnd()) as Dictionary<string, object>;
                    return content != null && content.ContainsKey("application") && Convert.ToString(content["application"]) == marker;
                }
            } catch { return false; }
        }

        public static bool FlowHealth()
        {
            try {
                var request = (HttpWebRequest)WebRequest.Create("http://127.0.0.1:18888/health");
                request.Proxy = null; request.Timeout = 1800;
                request.Headers[HttpRequestHeader.Authorization] = "Bearer sw-readonly-probe";
                request.Headers["X-Studiowright-Probe"] = "1";
                using (var response = request.GetResponse())
                using (var reader = new StreamReader(response.GetResponseStream()))
                {
                    var content = new JavaScriptSerializer().DeserializeObject(reader.ReadToEnd()) as Dictionary<string, object>;
                    return content != null && content.ContainsKey("application") && Convert.ToString(content["application"]) == "studiowright-console";
                }
            }
            catch (WebException error) {
                try { using (var response = error.Response as HttpWebResponse) {
                    if (response == null || response.StatusCode != HttpStatusCode.Unauthorized) return false;
                    using (var reader = new StreamReader(response.GetResponseStream())) {
                        var content = new JavaScriptSerializer().DeserializeObject(reader.ReadToEnd()) as Dictionary<string, object>;
                        return content != null && content.ContainsKey("error") && Convert.ToString(content["error"]) == "API Key 无效或已撤销。";
                    }
                }} catch { return false; }
            } catch { return false; }
        }

        public static bool WorkbenchReady() { return Health(18920, "/api/health", "unified-workbench"); }
        public static bool StackReady() { return WorkbenchReady() && FlowHealth() && Health(18922, "/health", "studiowright-unified-api"); }

        public static void StartManager()
        {
            if (Health(18890, "/health", "studiowright-chrome-manager") || PortOpen(18890)) return;
            string python = Path.Combine(Program.AppDir, @"runtime\pythonw.exe");
            string script = Path.Combine(Program.AppDir, "manager_bridge.py");
            if (!File.Exists(python) || !File.Exists(script)) return;
            var start = new ProcessStartInfo(python, "-B \"" + script + "\"");
            start.UseShellExecute = false; start.CreateNoWindow = true; start.WorkingDirectory = Program.AppDir;
            try { Process.Start(start); } catch { }
        }

        public static bool TryReuseConfiguredConnection()
        {
            string python=Path.Combine(Program.AppDir,@"runtime\python.exe");
            string script=Path.Combine(Program.AppDir,"reuse_existing.py");
            if (!File.Exists(python) || !File.Exists(script)) return false;
            try {
                var start=new ProcessStartInfo(python,"-B \"" + script + "\" --no-browser");
                start.UseShellExecute=false;start.CreateNoWindow=true;start.WorkingDirectory=Program.AppDir;
                using (var process=Process.Start(start)) {
                    if (!process.WaitForExit(25000)) { try { process.Kill(); } catch { } return false; }
                    return process.ExitCode==0 && WorkbenchReady();
                }
            } catch { return false; }
        }
    }

    sealed class SavedConnection
    {
        public string Host;
        public string User;
        public int Port;
        public string ProtectedPassword;
    }

    static class CredentialStore
    {
        static readonly byte[] Entropy = Encoding.UTF8.GetBytes("StudioWright Ubuntu credential v1");
        static readonly string FilePath = Path.Combine(Program.DataDir, "ubuntu-credentials.json");

        public static SavedConnection Load()
        {
            try
            {
                if (!File.Exists(FilePath)) return null;
                var value = new JavaScriptSerializer().Deserialize<SavedConnection>(File.ReadAllText(FilePath));
                if (value == null || String.IsNullOrWhiteSpace(value.Host) || String.IsNullOrWhiteSpace(value.User) ||
                    value.Port < 1 || value.Port > 65535 || String.IsNullOrEmpty(value.ProtectedPassword)) return null;
                return value;
            }
            catch { return null; }
        }

        public static string ReadPassword(SavedConnection value)
        {
            try
            {
                byte[] protectedBytes = Convert.FromBase64String(value.ProtectedPassword);
                byte[] plain = ProtectedData.Unprotect(protectedBytes, Entropy, DataProtectionScope.CurrentUser);
                try { return Encoding.UTF8.GetString(plain); }
                finally { Array.Clear(plain, 0, plain.Length); }
            }
            catch { return null; }
        }

        public static void Save(string host, string user, int port, string password)
        {
            if (String.IsNullOrEmpty(password)) return;
            byte[] plain = Encoding.UTF8.GetBytes(password);
            byte[] protectedBytes = ProtectedData.Protect(plain, Entropy, DataProtectionScope.CurrentUser);
            Array.Clear(plain, 0, plain.Length);
            Directory.CreateDirectory(Program.DataDir);
            var value = new SavedConnection { Host = host, User = user, Port = port,
                ProtectedPassword = Convert.ToBase64String(protectedBytes) };
            string temporary = FilePath + ".tmp-" + Guid.NewGuid().ToString("N");
            File.WriteAllText(temporary, new JavaScriptSerializer().Serialize(value), new UTF8Encoding(false));
            if (File.Exists(FilePath)) File.Delete(FilePath);
            File.Move(temporary, FilePath);
        }

        public static void Clear()
        {
            try { if (File.Exists(FilePath)) File.Delete(FilePath); } catch { }
        }

        public static bool Matches(SavedConnection value, string host, string user, int port)
        {
            return value != null && String.Equals(value.Host, host, StringComparison.OrdinalIgnoreCase) &&
                String.Equals(value.User, user, StringComparison.Ordinal) && value.Port == port;
        }
    }

    sealed class ConnectDialog : Form
    {
        readonly ComboBox servers = new ComboBox { Left=145, Top=27, Width=320, DropDownStyle=ComboBoxStyle.DropDownList };
        readonly Button scan = new Button { Left=475, Top=26, Width=90, Height=29, Text="重新查找" };
        readonly TextBox host = new TextBox { Left=145, Top=65, Width=420 };
        readonly TextBox user = new TextBox { Left=145, Top=28, Width=250 };
        readonly TextBox port = new TextBox { Left=470, Top=28, Width=95, Text="22" };
        readonly TextBox password = new TextBox { Left=145, Top=66, Width=250, UseSystemPasswordChar=true };
        readonly CheckBox remember = new CheckBox { Left=410, Top=65, Width=155, Text="记住密码" };
        readonly Button clearSaved = new Button { Left=410, Top=91, Width=155, Height=26, Text="清除已保存密码" };
        readonly Label state = new Label { Left=25, Top=412, Width=590, Height=42, Text="正在查找同一局域网内的 Ubuntu 算力中心……" };
        readonly Button connect = new Button { Left=385, Top=465, Width=140, Height=35, Text="连接算力中心" };
        readonly Button cancel = new Button { Left=535, Top=465, Width=80, Height=35, Text="取消" };
        SavedConnection saved;
        bool applyingSaved;
        bool passwordLoadedForEndpoint;
        bool connecting;
        public IConnectionTunnel NewTunnel;

        public ConnectDialog()
        {
            Text="连接 Ubuntu 算力中心"; Width=640; Height=550; StartPosition=FormStartPosition.CenterParent;
            ClientSize = new Size(640, 520); FormBorderStyle=FormBorderStyle.FixedDialog;
            MaximizeBox=false; MinimizeBox=false; ShowInTaskbar=false; BackColor=Color.FromArgb(247,249,252);
            Font=new Font("Segoe UI",9F); AutoScaleMode=AutoScaleMode.Dpi;
            AcceptButton=connect; CancelButton=cancel;
            var header=new Panel { Left=0, Top=0, Width=640, Height=76, BackColor=Color.FromArgb(31,54,92) };
            header.Controls.Add(new Label { Left=24, Top=14, Width=580, Height=28, ForeColor=Color.White,
                Font=new Font("Segoe UI Semibold",14F), Text="连接 Ubuntu 算力中心" });
            header.Controls.Add(new Label { Left=25, Top=44, Width=580, Height=22, ForeColor=Color.FromArgb(220,230,243),
                Text="自动发现服务器，确认指纹后建立安全 SSH 转发" });
            Controls.Add(header);
            var serverBox=new GroupBox { Left=24, Top=92, Width=592, Height=147, Text="服务器" };
            serverBox.Controls.Add(new Label { Left=18, Top=31, Width=115, Text="发现的服务" });
            serverBox.Controls.Add(new Label { Left=18, Top=69, Width=115, Text="Ubuntu 地址" });
            serverBox.Controls.Add(servers); serverBox.Controls.Add(scan); serverBox.Controls.Add(host);
            Controls.Add(serverBox);
            var authBox=new GroupBox { Left=24, Top=254, Width=592, Height=138, Text="登录信息" };
            authBox.Controls.Add(new Label { Left=18, Top=32, Width=115, Text="Ubuntu 用户名" });
            authBox.Controls.Add(new Label { Left=410, Top=32, Width=50, Text="端口" });
            authBox.Controls.Add(new Label { Left=18, Top=70, Width=115, Text="Ubuntu 密码" });
            authBox.Controls.Add(user); authBox.Controls.Add(port); authBox.Controls.Add(password);
            authBox.Controls.Add(remember); authBox.Controls.Add(clearSaved);
            Controls.Add(authBox);
            Controls.Add(new Label { Left=25, Top=400, Width=590, Height=20, ForeColor=Color.FromArgb(92,105,123),
                Text="密码使用 Windows 当前用户加密保存，仅用于匹配的 Ubuntu 地址。已配置 SSH 密钥时可留空。" });
            Controls.Add(connect);Controls.Add(cancel);Controls.Add(state);
            saved=CredentialStore.Load();
            if (saved!=null) { host.Text=saved.Host; user.Text=saved.User; port.Text=saved.Port.ToString(); ApplySavedPassword(); }
            servers.SelectedIndexChanged += delegate { var offer=servers.SelectedItem as Offer; if (offer!=null) {
                applyingSaved=true; host.Text=offer.Address; user.Text=offer.User; port.Text=offer.SshPort.ToString(); applyingSaved=false;
                ApplySavedPassword(); } };
            host.TextChanged += EndpointChanged; user.TextChanged += EndpointChanged; port.TextChanged += EndpointChanged;
            scan.Click += delegate { Find(); }; connect.Click += delegate { Connect(); };
            clearSaved.Click += delegate { CredentialStore.Clear(); saved=null; password.Clear(); remember.Checked=false;
                passwordLoadedForEndpoint=false; state.Text="已清除本机保存的 Ubuntu 密码。"; };
            cancel.Click += delegate { DialogResult=DialogResult.Cancel; Close(); };
            FormClosed += delegate { password.Clear(); if (DialogResult!=DialogResult.OK) StopTunnel(); };
            Shown += delegate { Find(); };
        }

        void EndpointChanged(object sender, EventArgs args)
        {
            if (applyingSaved || !passwordLoadedForEndpoint) return;
            password.Clear(); remember.Checked=false; passwordLoadedForEndpoint=false;
        }

        void ApplySavedPassword()
        {
            if (!CredentialStore.Matches(saved, host.Text.Trim(), user.Text.Trim(), ParsePort()))
            { password.Clear(); remember.Checked=false; passwordLoadedForEndpoint=false; return; }
            string secret=CredentialStore.ReadPassword(saved);
            if (String.IsNullOrEmpty(secret)) { password.Clear(); remember.Checked=false; passwordLoadedForEndpoint=false; return; }
            applyingSaved=true; password.Text=secret; remember.Checked=true; applyingSaved=false;
            passwordLoadedForEndpoint=true; state.Text="已载入本机保存的登录信息，可直接连接。";
        }

        int ParsePort()
        {
            int value; return Int32.TryParse(port.Text.Trim(), out value) ? value : 0;
        }

        void StopTunnel()
        {
            if(NewTunnel==null) return;
            NewTunnel.Dispose();
            NewTunnel=null;
        }

        async void Find()
        {
            scan.Enabled=false; state.Text="正在查找局域网中的算力中心……";
            try {
                var found=await Task.Run(() => Discovery.Scan());
                if (IsDisposed || connecting) return;
                servers.Items.Clear(); foreach (var offer in found) servers.Items.Add(offer);
                if (servers.Items.Count==1) servers.SelectedIndex=0;
                state.Text=servers.Items.Count==0 ? "未发现服务器，可输入地址，或检查两台设备是否在同一局域网。" :
                    "已发现 " + servers.Items.Count + " 台服务器。请选择后连接。";
            } catch { if (!IsDisposed && !connecting) state.Text="查找未完成，可以手动填写地址。"; }
            finally { if (!IsDisposed && !connecting) scan.Enabled=true; }
        }

        bool ApproveHost(string endpoint, string fingerprint)
        {
            if (IsDisposed || !IsHandleCreated) return false;
            try {
                return (bool)Invoke((Func<bool>)delegate {
                    return !IsDisposed && MessageBox.Show(this,
                        "服务器：" + endpoint + "\n指纹：" + fingerprint +
                        "\n\n请与 Ubuntu 管理员提供的指纹核对。确认一致后才发送密码。",
                        "确认 Ubuntu 服务器身份", MessageBoxButtons.YesNo, MessageBoxIcon.Question,
                        MessageBoxDefaultButton.Button2) == DialogResult.Yes;
                });
            } catch (InvalidOperationException) { return false; }
        }

        async void Connect()
        {
            if (connecting) return;
            IPAddress address; int sshPort;
            string h=host.Text.Trim(), u=user.Text.Trim();
            if (!IPAddress.TryParse(h,out address) || !Discovery.IsPrivate(address) ||
                !Regex.IsMatch(u,@"^[A-Za-z_][A-Za-z0-9_-]{0,63}$") || !Int32.TryParse(port.Text.Trim(),out sshPort) || sshPort<1 || sshPort>65535)
            { state.Text="请填写有效的内网地址、Ubuntu 用户名和端口。"; return; }
            if (Connection.PortOpen(18920) || Connection.PortOpen(18888) || Connection.PortOpen(18922))
            { state.Text="本机连接端口正在使用，请先确认现有算力中心连接。"; return; }
            h=address.ToString();
            string secret=password.Text;
            string secretForSave=secret;
            password.Clear();
            string ssh=Path.Combine(Environment.SystemDirectory,@"OpenSSH\ssh.exe");
            if (secret.Length==0 && !File.Exists(ssh)) { state.Text="密钥连接需要 Windows OpenSSH；也可在此填写 Ubuntu 密码连接。"; return; }
            connecting=true;
            connect.Enabled=scan.Enabled=false;
            servers.Enabled=host.Enabled=user.Enabled=port.Enabled=password.Enabled=false;
            state.Text="正在连接 Ubuntu 并检查算力中心……";
            string forwards=" -L 127.0.0.1:18920:127.0.0.1:18920 -L 127.0.0.1:18888:127.0.0.1:18888 -L 127.0.0.1:18922:127.0.0.1:18922";
            try {
                var ready=await Task.Run(() => {
                    bool passwordLogin=secret.Length!=0;
                    IConnectionTunnel candidate=null;
                    try {
                        if (passwordLogin) {
                            int[] ports={18920,18888,18922};
                            candidate=PanelSsh.Open(h,sshPort,u,secret,Path.Combine(Program.DataDir,"UbuntuHostKeys"),
                                fingerprint => ApproveHost(h+":"+sshPort,fingerprint),ports,ports);
                        } else {
                            var start=new ProcessStartInfo(ssh,"-N -T -o BatchMode=yes -o StrictHostKeyChecking=yes -o ConnectTimeout=15 -o ExitOnForwardFailure=yes -o ServerAliveInterval=30 -p " + sshPort + forwards + " " + u + "@" + h);
                            start.UseShellExecute=false; start.CreateNoWindow=true;
                            candidate=new OpenSshTunnel(Process.Start(start));
                        }
                        for(int i=0;i<15;i++) {
                            if (IsDisposed) return null;
                            if (!candidate.IsAlive) break;
                            if (Connection.StackReady()) {
                                var result=candidate; candidate=null; return result;
                            }
                            Thread.Sleep(400);
                        }
                        throw new InvalidDataException(passwordLogin ?
                            "已尝试连接，但算力中心服务未通过检查。请核对 Ubuntu 服务状态。" :
                            "密钥连接未完成。请核对已信任的服务器和 SSH 密钥，或在面板中填写密码。");
                    } finally { secret=null; if(candidate!=null) candidate.Dispose(); }
                });
                if (IsDisposed) { if(ready!=null) ready.Dispose(); return; }
                if (ready!=null) {
                    if (remember.Checked && secretForSave.Length!=0) CredentialStore.Save(h,u,sshPort,secretForSave);
                    else if (!remember.Checked) CredentialStore.Clear();
                    secretForSave=null;
                    NewTunnel=ready; Connection.StartManager(); DialogResult=DialogResult.OK; Close();
                }
            } catch (Renci.SshNet.Common.SshAuthenticationException) {
                if (!IsDisposed) state.Text="Ubuntu 拒绝了密码登录，请核对用户名、密码及服务器登录设置。";
            } catch (InvalidDataException error) {
                if (!IsDisposed) state.Text=error.Message;
            } catch {
                if (!IsDisposed) state.Text="无法建立连接，请核对 Ubuntu 地址、端口及本机网络。";
            } finally {
                secretForSave=null;
                connecting=false;
                if (!IsDisposed) {
                    connect.Enabled=scan.Enabled=true;
                    servers.Enabled=host.Enabled=user.Enabled=port.Enabled=password.Enabled=true;
                }
            }
        }
    }

    sealed class DesktopWindow : Form
    {
        readonly WebView2 web = new WebView2 { Dock=DockStyle.Fill };
        readonly Label message = new Label { Dock=DockStyle.Fill, TextAlign=ContentAlignment.MiddleCenter, Text="正在连接算力中心……" };
        readonly NotifyIcon tray;
        readonly ToolStripStatusLabel status = new ToolStripStatusLabel("正在连接…");
        IConnectionTunnel tunnel;
        bool exiting, connectionBusy, connectionDialogOpen, wasDisconnected, monitoring, navigationFailed;
        readonly System.Windows.Forms.Timer connectionTimer = new System.Windows.Forms.Timer { Interval=5000 };
        DateTime nextReconnect = DateTime.MinValue;
        int reconnectFailures;

        public DesktopWindow()
        {
            Text="算力中心" + Program.VersionLabel(); Width=1380; Height=920; MinimumSize=new Size(800,560); StartPosition=FormStartPosition.CenterScreen;
            Icon=Program.BrandIcon(32);
            var bar=new StatusStrip(); var reconnect=new ToolStripDropDownButton("连接");
            reconnect.DropDownItems.Add("重新连接 Ubuntu",null,delegate { OpenConnection(); });
            reconnect.DropDownItems.Add("刷新页面",null,delegate { if (web.CoreWebView2!=null) web.Reload(); });
            bar.Items.Add(reconnect);bar.Items.Add(status);
            Controls.Add(message);Controls.Add(bar);
            var menu=new ContextMenuStrip(); menu.Items.Add("打开算力中心",null,delegate { RestoreWindow(); });
            menu.Items.Add("退出",null,delegate { exiting=true; Close(); });
            tray=new NotifyIcon { Icon=Program.BrandIcon(16), Text="算力中心", Visible=true, ContextMenuStrip=menu };
            tray.DoubleClick+=delegate { RestoreWindow(); };
            Resize+=delegate { if (WindowState==FormWindowState.Minimized) Hide(); };
            FormClosing+=delegate(object sender, FormClosingEventArgs e) {
                if (!exiting && e.CloseReason==CloseReason.UserClosing) { e.Cancel=true; Hide(); }
            };
            FormClosed+=delegate { connectionTimer.Stop(); connectionTimer.Dispose(); tray.Visible=false;tray.Dispose();if(tunnel!=null) tunnel.Dispose(); };
            connectionTimer.Tick+=async delegate { await CheckConnection(); };
            Shown+=async delegate {
                connectionBusy=true;
                bool ready=await Task.Run(() => Connection.WorkbenchReady());
                if (!ready) ready=await Task.Run(() => Connection.TryReuseConfiguredConnection());
                if (IsDisposed) return;
                if (ready) { Connection.StartManager(); ShowWorkbench(); } else OpenConnection();
                connectionBusy=false;
                connectionTimer.Start();
            };
        }

        public void RestoreWindow() { if (IsDisposed) return; Show(); WindowState=FormWindowState.Normal; Activate(); }

        public void RequestExit()
        {
            if (IsDisposed) return;
            exiting = true;
            Close();
        }

        void OpenConnection()
        {
            if (connectionDialogOpen || monitoring) return;
            connectionDialogOpen=true;
            try {
                using(var dialog=new ConnectDialog()) {
                    if(dialog.ShowDialog(this)==DialogResult.OK) {
                        if(tunnel!=null) tunnel.Dispose();
                        tunnel=dialog.NewTunnel;
                        reconnectFailures=0; wasDisconnected=false;
                        ShowWorkbench();
                    }
                    else if (!Connection.WorkbenchReady()) { status.Text="尚未连接 · 将自动重试";message.Text="连接中断，将自动重试。也可点击左下角“连接”。"; }
                }
            } finally { connectionDialogOpen=false; }
        }

        async Task CheckConnection()
        {
            if (connectionBusy || connectionDialogOpen || monitoring || exiting || IsDisposed) return;
            monitoring=true;
            try {
                bool healthy=await Task.Run(() => Connection.StackReady());
                if (IsDisposed || exiting) return;
                if (healthy) {
                    bool recovered=wasDisconnected;
                    wasDisconnected=false; reconnectFailures=0; nextReconnect=DateTime.MinValue;
                    status.Text="已连接 Ubuntu 算力中心 · 断线后自动重连";
                    if (recovered) {
                        if (web.CoreWebView2==null || navigationFailed) ShowWorkbench();
                        else await web.CoreWebView2.ExecuteScriptAsync("window.dispatchEvent(new CustomEvent('studiowright-connection',{detail:{connected:true}}));");
                    }
                    return;
                }
                wasDisconnected=true;
                status.Text="连接已断开 · 正在自动重连，页面内容已保留";
                if (web.CoreWebView2!=null)
                    await web.CoreWebView2.ExecuteScriptAsync("window.dispatchEvent(new CustomEvent('studiowright-connection',{detail:{connected:false}}));");
                if (DateTime.UtcNow<nextReconnect) return;
                bool ready=await Task.Run(() => {
                    if (tunnel!=null) {
                        if (Connection.StackReady()) return true;
                        if (!tunnel.Reconnect()) return false;
                        for (int i=0;i<10;i++) {
                            if (Connection.StackReady()) return true;
                            Thread.Sleep(400);
                        }
                        return false;
                    }
                    return Connection.TryReuseConfiguredConnection();
                });
                if (IsDisposed || exiting) return;
                if (ready) {
                    wasDisconnected=false; reconnectFailures=0;
                    status.Text="连接已恢复 · 已重新读取状态";
                    if (web.CoreWebView2==null || navigationFailed) ShowWorkbench();
                    else await web.CoreWebView2.ExecuteScriptAsync("window.dispatchEvent(new CustomEvent('studiowright-connection',{detail:{connected:true}}));");
                } else {
                    reconnectFailures++;
                    int seconds=Math.Min(30,5*reconnectFailures);
                    nextReconnect=DateTime.UtcNow.AddSeconds(seconds);
                    status.Text="暂时无法连接 Ubuntu · "+seconds+" 秒后自动重试；请确认主机已开机";
                }
            } catch {
                nextReconnect=DateTime.UtcNow.AddSeconds(15);
                if (!IsDisposed) status.Text="连接中断 · 15 秒后自动重试";
            } finally { monitoring=false; }
        }

        async void ShowWorkbench()
        {
            try {
                if (web.CoreWebView2==null) {
                    var environment=await CoreWebView2Environment.CreateAsync(null,Program.ProfileDir);
                    await web.EnsureCoreWebView2Async(environment);
                    web.CoreWebView2.NavigationCompleted+=delegate(object sender, CoreWebView2NavigationCompletedEventArgs e) { navigationFailed=!e.IsSuccess; };
                    web.CoreWebView2.NewWindowRequested+=delegate(object sender, CoreWebView2NewWindowRequestedEventArgs e) {
                        e.Handled=true;
                        Uri uri;
                        if (Uri.TryCreate(e.Uri,UriKind.Absolute,out uri) && (uri.Scheme=="http" || uri.Scheme=="https")) {
                            var child=new EmbeddedWindow(uri,environment); child.Show(this);
                        }
                    };
                }
                if (!Controls.Contains(web)) { Controls.Add(web);web.BringToFront(); }
                web.Source=new Uri(Program.Workbench); status.Text="已连接 Ubuntu 算力中心 · 最小化后收纳到系统托盘";
            } catch { status.Text="桌面窗口启动失败";message.Text="无法启动桌面显示组件，请检查 WebView2 运行环境。"; }
        }
    }

    sealed class EmbeddedWindow : Form
    {
        public EmbeddedWindow(Uri uri, CoreWebView2Environment environment)
        {
            Text="算力中心 · 附加窗口";Width=1200;Height=800;StartPosition=FormStartPosition.CenterParent;
            Icon=Program.BrandIcon(32);
            var view=new WebView2 { Dock=DockStyle.Fill };Controls.Add(view);
            Shown+=async delegate {
                try { await view.EnsureCoreWebView2Async(environment);
                    view.CoreWebView2.NewWindowRequested+=delegate(object sender,CoreWebView2NewWindowRequestedEventArgs e) {
                        e.Handled=true;Uri next;
                        if(Uri.TryCreate(e.Uri,UriKind.Absolute,out next) && (next.Scheme=="http" || next.Scheme=="https"))
                            new EmbeddedWindow(next,environment).Show(this);
                    };
                    view.Source=uri;
                } catch { Text="附加窗口无法打开"; }
            };
        }
    }
}
