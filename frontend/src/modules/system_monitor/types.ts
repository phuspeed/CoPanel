export interface ProcessInfo {
  pid: number;
  name: string;
  username?: string | null;
  cpu_percent?: number;
  memory_percent?: number;
  rss?: number;
  status?: string | null;
  num_threads?: number | null;
  create_time?: number | null;
  ppid?: number | null;
  cmdline_preview?: string;
  protected?: boolean;
  app_group?: string;
}

export interface ProcessGroup {
  group: string;
  count: number;
  cpu_percent: number;
  memory_percent: number;
  rss: number;
  num_threads: number;
  users: string[];
  pids: number[];
  protected: boolean;
  has_running: boolean;
  children: ProcessInfo[];
}

export interface ProcessDetail extends ProcessInfo {
  vms?: number;
  exe?: string | null;
  cwd?: string | null;
  cmdline?: string[];
  connections_tcp_udp?: number | null;
}

export interface DiskPartition {
  device: string;
  mountpoint: string;
  fstype: string;
  total: number;
  used: number;
  free: number;
  percent: number;
}

export interface NetworkInterfaceInfo {
  name: string;
  is_up: boolean;
  speed_mbps: number | null;
  ipv4: string[];
  ipv6: string[];
  mac: string | null;
}

export interface ServerInfo {
  system: string;
  platform: string;
  os_pretty?: string;
  kernel?: string;
  hostname: string;
  processor: string;
  cpu_model?: string;
  machine?: string;
  physical_cores?: number;
  logical_cores?: number;
  virtualization?: string | null;
  boot_time: number;
  uptime_seconds: number;
  memory_total?: number;
  swap_total?: number;
  disks?: DiskPartition[];
  disk_aggregate?: {
    total: number;
    used: number;
    free: number;
    percent: number;
    filesystems_count: number;
  } | null;
  interfaces?: NetworkInterfaceInfo[];
}

export interface SystemStats {
  system: {
    system: string;
    platform: string;
    os_pretty?: string;
    kernel?: string;
    hostname: string;
    processor: string;
    cpu_model?: string;
    machine?: string;
    physical_cores?: number;
    logical_cores?: number;
    virtualization?: string | null;
    boot_time: number;
    uptime_seconds: number;
  };
  cpu: {
    percent: number;
    count: number;
    physical_cores?: number;
    logical_cores?: number;
    load_avg?: number[];
    frequency?: {
      current: number;
      min: number;
      max: number;
    } | null;
  };
  memory: {
    total: number;
    used: number;
    free: number;
    percent: number;
    available: number;
    cached?: number;
    buffers?: number;
    swap: {
      total: number;
      used: number;
      free: number;
      percent: number;
    };
  };
  disk: {
    partitions: DiskPartition[];
    aggregate?: {
      total: number;
      used: number;
      free: number;
      percent: number;
      filesystems_count: number;
    };
    io?: {
      read_bytes: number;
      write_bytes: number;
      read_bytes_per_sec: number;
      write_bytes_per_sec: number;
    };
  };
  network: {
    bytes_sent: number;
    bytes_recv: number;
    packets_sent: number;
    packets_recv: number;
    rx_bytes_per_sec?: number;
    tx_bytes_per_sec?: number;
    connections: number;
  };
  processes: {
    total: number;
    threads?: number;
    running: number;
    sleeping?: number;
    stopped?: number;
    zombie?: number;
  };
  top_processes?: ProcessInfo[];
  pm2?: Pm2Process[];
}

export interface ConnectionInfo {
  protocol: string;
  local_address: string;
  local_port: number | null;
  remote_address: string;
  remote_port: number | null;
  state: string;
  pid: number | null;
  process_name: string;
}

export interface ConnectionsResponse {
  items: ConnectionInfo[];
  total: number;
  listening_count: number;
  established_count: number;
  source: string;
}

export interface ServiceInfo {
  unit: string;
  name: string;
  description: string;
  load_state: string;
  active_state: string;
  sub_state: string;
  enabled_state: string;
  protected: boolean;
  protected_reason?: string | null;
}

export interface ServicesResponse {
  available: boolean;
  reason?: string | null;
  items: ServiceInfo[];
}

export interface Pm2Process {
  name: string;
  pm_id: number;
  monit?: {
    memory?: number;
    cpu?: number;
  };
  pm2_env?: {
    status?: string;
    restart_time?: number;
  };
}

export interface SparkHistory {
  cpu: number[];
  mem: number[];
  disk: number[];
  net: number[];
  load: number[];
}

export type ActiveTab = 'processes' | 'connections' | 'services' | 'pm2';
export type SortField = 'name' | 'pid' | 'username' | 'cpu_percent' | 'rss' | 'num_threads' | 'status';
