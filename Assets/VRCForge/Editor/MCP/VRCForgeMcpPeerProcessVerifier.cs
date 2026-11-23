using System;
using System.Diagnostics;
using System.IO;
using System.Net;
using System.Net.Sockets;
using System.Runtime.InteropServices;

namespace VRCForge.Editor
{
    // Narrow Windows-only TCP peer pairing performed during MCP handshake
    // (server/discover). It reads the OS TCP owner table instead of any
    // caller-supplied PID, checks that the peer process is vrcforge_backend.exe
    // regardless of installation directory or symlinks/junctions, and pairs
    // the connection with a SessionState session token for subsequent calls.
    internal sealed class VRCForgeMcpPeerProcessEvidence
    {
        internal int ProcessId { get; private set; }
        internal string ProcessName { get; private set; }
        internal string ProcessPath { get; private set; }
        internal long ProcessStartTimeUtcTicks { get; private set; }

        internal VRCForgeMcpPeerProcessEvidence(
            int processId,
            string processName,
            string processPath,
            long processStartTimeUtcTicks)
        {
            ProcessId = processId;
            ProcessName = processName;
            ProcessPath = processPath;
            ProcessStartTimeUtcTicks = processStartTimeUtcTicks;
        }
    }

    internal static class VRCForgeMcpPeerProcessVerifier
    {
        private const int AfInet = 2;
        private const int TcpTableOwnerPidAll = 5;
        private const int ErrorInsufficientBuffer = 122;

        [StructLayout(LayoutKind.Sequential)]
        private struct MibTcpRowOwnerPid
        {
            internal uint State;
            internal uint LocalAddress;
            internal uint LocalPort;
            internal uint RemoteAddress;
            internal uint RemotePort;
            internal uint OwningPid;
        }

        [DllImport("iphlpapi.dll", SetLastError = true)]
        private static extern uint GetExtendedTcpTable(
            IntPtr tcpTable,
            ref int outBufferLength,
            bool sort,
            int ipVersion,
            int tableClass,
            uint reserved);

        internal static bool TryScreenManagedBackendPeer(TcpClient client, out VRCForgeMcpPeerProcessEvidence evidence)
        {
            evidence = null;
            if (Environment.OSVersion.Platform != PlatformID.Win32NT || client == null || client.Client == null)
            {
                return false;
            }

            try
            {
                var local = client.Client.LocalEndPoint as IPEndPoint;
                var remote = client.Client.RemoteEndPoint as IPEndPoint;
                if (!IsStrictLoopback(local) || !IsStrictLoopback(remote))
                {
                    return false;
                }

                var processId = FindTcpOwnerProcessId(local, remote);
                if (processId <= 0)
                {
                    return false;
                }

                long processStartTimeUtcTicks;
                var processPath = ReadExpectedProcessPath(processId, "vrcforge_backend", out processStartTimeUtcTicks);
                if (string.IsNullOrEmpty(processPath) || processStartTimeUtcTicks <= 0)
                {
                    return false;
                }

                evidence = new VRCForgeMcpPeerProcessEvidence(
                    processId,
                    Path.GetFileName(processPath),
                    processPath,
                    processStartTimeUtcTicks);
                return true;
            }
            catch (Exception)
            {
                evidence = null;
                return false;
            }
        }

        private static bool IsStrictLoopback(IPEndPoint endpoint)
        {
            return endpoint != null
                && endpoint.AddressFamily == AddressFamily.InterNetwork
                && endpoint.Address != null
                && endpoint.Address.Equals(IPAddress.Loopback)
                && endpoint.Port > 0;
        }

        private static int FindTcpOwnerProcessId(IPEndPoint local, IPEndPoint remote)
        {
            var bytesNeeded = 0;
            var status = GetExtendedTcpTable(IntPtr.Zero, ref bytesNeeded, false, AfInet, TcpTableOwnerPidAll, 0);
            if (status != ErrorInsufficientBuffer || bytesNeeded <= sizeof(uint))
            {
                return 0;
            }

            var memory = IntPtr.Zero;
            try
            {
                memory = Marshal.AllocHGlobal(bytesNeeded);
                status = GetExtendedTcpTable(memory, ref bytesNeeded, false, AfInet, TcpTableOwnerPidAll, 0);
                if (status != 0)
                {
                    return 0;
                }
                var count = Marshal.ReadInt32(memory);
                if (count < 0 || count > 65535)
                {
                    return 0;
                }
                var rowSize = Marshal.SizeOf(typeof(MibTcpRowOwnerPid));
                var expectedLocalAddress = ToTcpAddress(remote.Address);
                var expectedLocalPort = ToTcpPort(remote.Port);
                var expectedRemoteAddress = ToTcpAddress(local.Address);
                var expectedRemotePort = ToTcpPort(local.Port);
                for (var index = 0; index < count; index++)
                {
                    var rowAddress = IntPtr.Add(memory, sizeof(uint) + (index * rowSize));
                    var row = (MibTcpRowOwnerPid)Marshal.PtrToStructure(rowAddress, typeof(MibTcpRowOwnerPid));
                    if (row.LocalAddress == expectedLocalAddress
                        && (row.LocalPort & 0xffffU) == expectedLocalPort
                        && row.RemoteAddress == expectedRemoteAddress
                        && (row.RemotePort & 0xffffU) == expectedRemotePort
                        && row.OwningPid > 0 && row.OwningPid <= int.MaxValue)
                    {
                        return (int)row.OwningPid;
                    }
                }
                return 0;
            }
            finally
            {
                if (memory != IntPtr.Zero)
                {
                    Marshal.FreeHGlobal(memory);
                }
            }
        }

        private static uint ToTcpAddress(IPAddress address)
        {
            var bytes = address.GetAddressBytes();
            if (bytes == null || bytes.Length != 4)
            {
                throw new InvalidOperationException();
            }
            return BitConverter.ToUInt32(bytes, 0);
        }

        private static uint ToTcpPort(int port)
        {
            if (port <= 0 || port > 65535)
            {
                throw new ArgumentOutOfRangeException("port");
            }
            return (uint)(((port & 0xff) << 8) | ((port >> 8) & 0xff));
        }

        internal static string ReadExpectedProcessPath(int processId, string expectedName, out long startTimeUtcTicks)
        {
            startTimeUtcTicks = 0;
            try
            {
                using (var process = Process.GetProcessById(processId))
                {
                    var name = process.ProcessName;
                    var path = process.MainModule == null ? null : process.MainModule.FileName;
                    var expectedExeName = expectedName + ".exe";
                    if (string.IsNullOrEmpty(name) || string.IsNullOrEmpty(path)
                        || !string.Equals(name, expectedName, StringComparison.OrdinalIgnoreCase)
                        || !string.Equals(Path.GetFileName(path), expectedExeName, StringComparison.OrdinalIgnoreCase))
                    {
                        return null;
                    }
                    startTimeUtcTicks = process.StartTime.ToUniversalTime().Ticks;
                    return path;
                }
            }
            catch (Exception)
            {
                return null;
            }
        }
    }
}
