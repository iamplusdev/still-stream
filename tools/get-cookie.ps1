# 独立版：从本机喜马拉雅 PC 客户端读登录 Cookie，打印并复制到剪贴板。
# 不依赖 stillstream / Python，只用 Windows 自带的 PowerShell 和 winsqlite3.dll。
# 用法：整段贴进 PowerShell 回车；或 powershell -ExecutionPolicy Bypass -File get-cookie.ps1
# 参数：-NoCopy 只打印不写剪贴板
param([switch]$NoCopy)

& {
    $ErrorActionPreference = 'Stop'

    $db = Join-Path $env:APPDATA 'Ximalaya SetUp\db\xima.db'
    if (-not (Test-Path -LiteralPath $db)) {
        Write-Host "找不到 $db"
        Write-Host '请确认这台电脑已安装并登录官方喜马拉雅 PC 客户端。'
        return
    }

    # 客户端开着时库可能是 WAL 模式：连同 -wal / -shm 拷一份到临时目录再读，不锁客户端
    $tmp = Join-Path $env:TEMP ('xima-cookie-' + [guid]::NewGuid().ToString('N'))
    New-Item -ItemType Directory -Path $tmp | Out-Null
    $cookie = $null
    $err = $null
    try {
        Copy-Item -LiteralPath $db -Destination (Join-Path $tmp 'xima.db')
        foreach ($suffix in '-wal', '-shm') {
            $side = $db + $suffix
            if (Test-Path -LiteralPath $side) {
                Copy-Item -LiteralPath $side -Destination (Join-Path $tmp ('xima.db' + $suffix))
            }
        }

        if (-not ('XimaCookie' -as [type])) {
            Add-Type -TypeDefinition @'
using System;
using System.Collections.Generic;
using System.Runtime.InteropServices;
using System.Text;

public static class XimaCookie {
    [DllImport("winsqlite3.dll", CallingConvention = CallingConvention.Cdecl)]
    private static extern int sqlite3_open_v2(byte[] filename, out IntPtr db, int flags, IntPtr vfs);
    [DllImport("winsqlite3.dll", CallingConvention = CallingConvention.Cdecl)]
    private static extern int sqlite3_close(IntPtr db);
    [DllImport("winsqlite3.dll", CallingConvention = CallingConvention.Cdecl)]
    private static extern int sqlite3_prepare_v2(IntPtr db, byte[] sql, int nByte, out IntPtr stmt, IntPtr tail);
    [DllImport("winsqlite3.dll", CallingConvention = CallingConvention.Cdecl)]
    private static extern int sqlite3_step(IntPtr stmt);
    [DllImport("winsqlite3.dll", CallingConvention = CallingConvention.Cdecl)]
    private static extern IntPtr sqlite3_column_text(IntPtr stmt, int index);
    [DllImport("winsqlite3.dll", CallingConvention = CallingConvention.Cdecl)]
    private static extern int sqlite3_column_bytes(IntPtr stmt, int index);
    [DllImport("winsqlite3.dll", CallingConvention = CallingConvention.Cdecl)]
    private static extern int sqlite3_finalize(IntPtr stmt);
    [DllImport("winsqlite3.dll", CallingConvention = CallingConvention.Cdecl)]
    private static extern IntPtr sqlite3_errmsg(IntPtr db);

    private static byte[] Utf8z(string text) {
        byte[] raw = Encoding.UTF8.GetBytes(text);
        byte[] z = new byte[raw.Length + 1];
        Array.Copy(raw, z, raw.Length);
        return z;
    }

    private static string ErrorText(IntPtr db) {
        return Marshal.PtrToStringAnsi(sqlite3_errmsg(db));
    }

    private static string ColumnText(IntPtr stmt, int index) {
        IntPtr ptr = sqlite3_column_text(stmt, index);
        if (ptr == IntPtr.Zero) return "";
        int n = sqlite3_column_bytes(stmt, index);
        byte[] buf = new byte[n];
        Marshal.Copy(ptr, buf, 0, n);
        return Encoding.UTF8.GetString(buf);
    }

    public static string Read(string path) {
        IntPtr db;
        // 0x00000002 = SQLITE_OPEN_READWRITE（读的是临时副本，能让 SQLite 自行合并 -wal）
        int rc = sqlite3_open_v2(Utf8z(path), out db, 0x00000002, IntPtr.Zero);
        if (rc != 0) throw new Exception("打不开客户端数据库：" + ErrorText(db));
        try {
            IntPtr stmt;
            byte[] sql = Encoding.UTF8.GetBytes(
                "SELECT name, value FROM Cookie WHERE value IS NOT NULL AND value != '' " +
                "AND domain LIKE '%ximalaya.com'");
            rc = sqlite3_prepare_v2(db, sql, sql.Length, out stmt, IntPtr.Zero);
            if (rc != 0) throw new Exception("读不了 Cookie 表：" + ErrorText(db));
            try {
                List<string> pairs = new List<string>();
                bool hasToken = false;
                while (sqlite3_step(stmt) == 100) {
                    string name = ColumnText(stmt, 0).Trim();
                    string value = ColumnText(stmt, 1).Trim();
                    if (name.Length == 0 || value.Length == 0) continue;
                    pairs.Add(name + "=" + value);
                    if (name.EndsWith("&_token")) hasToken = true;
                }
                if (pairs.Count == 0)
                    throw new Exception("客户端库里没有 Cookie：请先在 PC 客户端登录一次");
                if (!hasToken)
                    throw new Exception("缺少 1&_token：请先在 PC 客户端重新登录；若客户端开着，先完全退出（含托盘）再试");
                return string.Join("; ", pairs.ToArray());
            } finally {
                sqlite3_finalize(stmt);
            }
        } finally {
            sqlite3_close(db);
        }
    }
}
'@
        }

        $cookie = [XimaCookie]::Read((Join-Path $tmp 'xima.db'))
    } catch {
        $err = $_.Exception.Message
        if ($_.Exception.InnerException) { $err = $_.Exception.InnerException.Message }
    } finally {
        Remove-Item -LiteralPath $tmp -Recurse -Force -ErrorAction SilentlyContinue
    }

    if ($err) {
        Write-Host "[error] $err"
        return
    }

    Write-Host ''
    Write-Host ("已读取 Cookie（{0} 字符）" -f $cookie.Length)
    if ($NoCopy) {
        Write-Host '（-NoCopy：未写剪贴板，手动选中下面那行复制）'
    } else {
        $cookie | Set-Clipboard
        Write-Host '已复制到剪贴板：到 NAS 控制台的 设置 → 账号与网络 → Cookie 粘贴整串后点保存。'
    }
    Write-Host ''
    Write-Host $cookie
}
