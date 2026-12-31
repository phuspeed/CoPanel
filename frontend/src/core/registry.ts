/**
 * CoPanel Frontend Module Registry
 * Core modules: Vite glob at build time.
 * AppStore extensions: runtime load from /extensions/ (no full panel rebuild).
 */

import React from 'react';
import ExtensionModuleHost from './ExtensionModuleHost';
import { mountExtensionStylesheet } from './extensionStylesheet';

export const EXTENSIONS_UPDATED_EVENT = 'copanel:extensions-updated';

export interface ModuleConfig {
  /** Stable module id (folder name for core, manifest id for extensions). */
  id: string;
  name: string;
  icon: string;
  path: string;
  component: React.ComponentType<any>;
  description?: string;
  /** Sidebar / launcher sort order (lower first). */
  order?: number;
  /** Locale → display label (e.g. { en, vi }). */
  labels?: Record<string, string>;
  windowMode?: boolean;
  backgroundPolicy?: 'default' | 'keep-running';
  keepMountedOnMinimize?: boolean;
  defaultWindowSize?: { width: number; height: number };
  singleton?: boolean;
  pinned?: boolean;
  minWindowSize?: { width: number; height: number };
  adminOnly?: boolean;
  /** AppStore extension module id (same as id when loaded from manifest). */
  extensionId?: string;
}

export interface ExtensionManifest {
  schema: number;
  id: string;
  name: string;
  path: string;
  icon?: string;
  description?: string;
  order?: number;
  labels?: Record<string, string>;
  windowMode?: boolean;
  backgroundPolicy?: 'default' | 'keep-running';
  keepMountedOnMinimize?: boolean;
  defaultWindowSize?: { width: number; height: number };
  pinned?: boolean;
  core_ui?: string;
  version?: string;
}

interface ExtensionIndexEntry {
  id: string;
  path?: string;
  name?: string;
  manifest_url?: string;
  module_url?: string;
}

function moduleSortKey(a: ModuleConfig, b: ModuleConfig): number {
  const ao = typeof a.order === 'number' ? a.order : 1000;
  const bo = typeof b.order === 'number' ? b.order : 1000;
  if (ao !== bo) return ao - bo;
  return a.name.localeCompare(b.name);
}

class ModuleRegistry {
  private coreModules: Map<string, ModuleConfig> = new Map();
  private extensionModules: Map<string, ModuleConfig> = new Map();
  private extensionsLoaded = false;
  private loadPromise: Promise<void> | null = null;

  constructor() {
    this.loadCoreModules();
  }

  private loadCoreModules(): void {
    const moduleConfigs = (import.meta as any).glob('../modules/*/config.ts', {
      eager: true,
    }) as Record<string, any>;

    for (const [filePath, module] of Object.entries(moduleConfigs)) {
      try {
        const config = module.default || module;
        if (!config.name || !config.path || !config.component) {
          console.warn(`Invalid module config in ${filePath}: missing required fields`);
          continue;
        }
        const idMatch = filePath.match(/\/modules\/([^/]+)\/config\.ts$/);
        const id = idMatch?.[1] ?? config.name.toLowerCase().replace(/\s+/g, '_');
        this.registerCoreModule({ ...config, id });
        console.log(`✓ Registered core module: ${config.name} (${id})`);
      } catch (error) {
        console.error(`Failed to load module from ${filePath}:`, error);
      }
    }
  }

  private registerCoreModule(
    config: Partial<ModuleConfig> & Pick<ModuleConfig, 'id' | 'name' | 'path' | 'component'>,
  ) {
    this.coreModules.set(config.id, {
      id: config.id,
      name: config.name,
      icon: config.icon || 'Grid',
      path: config.path,
      component: config.component,
      description: config.description || '',
      order: config.order,
      labels: config.labels,
      windowMode: config.windowMode === true,
      backgroundPolicy: config.backgroundPolicy === 'keep-running' ? 'keep-running' : 'default',
      keepMountedOnMinimize: config.keepMountedOnMinimize === true,
      defaultWindowSize: config.defaultWindowSize,
      singleton: config.singleton,
      pinned: config.pinned === true,
      minWindowSize: config.minWindowSize,
      adminOnly: config.adminOnly === true,
      extensionId: config.extensionId,
    });
  }

  private wrapExtensionComponent(
    extensionId: string,
    component: React.ComponentType<any>,
  ): React.ComponentType<any> {
    const Inner = component;
    function ExtensionHostedModule(props: Record<string, unknown>) {
      return React.createElement(ExtensionModuleHost, {
        extensionId,
        children: React.createElement(Inner, props),
      });
    }
    ExtensionHostedModule.displayName = `Extension(${extensionId})`;
    return ExtensionHostedModule;
  }

  private registerExtension(manifest: ExtensionManifest, component: React.ComponentType<any>) {
    if (this.coreModules.has(manifest.id)) {
      console.log(`Skipping extension ${manifest.id}: built-in module already registered`);
      return;
    }
    const hosted = this.wrapExtensionComponent(manifest.id, component);
    const mod: ModuleConfig = {
      id: manifest.id,
      name: manifest.name,
      icon: manifest.icon || 'Grid',
      path: manifest.path,
      component: hosted,
      description: manifest.description || '',
      order: manifest.order,
      labels: manifest.labels,
      windowMode: manifest.windowMode === true,
      backgroundPolicy:
        manifest.backgroundPolicy === 'keep-running' || manifest.keepMountedOnMinimize === true
          ? 'keep-running'
          : 'default',
      keepMountedOnMinimize: manifest.keepMountedOnMinimize === true,
      defaultWindowSize: manifest.defaultWindowSize,
      pinned: manifest.pinned === true,
      extensionId: manifest.id,
    };
    this.extensionModules.set(manifest.id, mod);
    console.log(`✓ Registered extension: ${manifest.name} (${manifest.id})`);
  }

  private mergedModules(): ModuleConfig[] {
    const merged = new Map<string, ModuleConfig>(this.coreModules);
    for (const [id, mod] of this.extensionModules) {
      if (!merged.has(id)) merged.set(id, mod);
    }
    return Array.from(merged.values()).sort(moduleSortKey);
  }

  /** Load AppStore extensions (API with JWT, static index.json fallback). */
  async loadExtensions(): Promise<void> {
    if (this.extensionsLoaded) return;
    if (!this.loadPromise) {
      this.loadPromise = this.fetchAndRegisterExtensions();
    }
    await this.loadPromise;
  }

  /** Refetch extension index/manifests (e.g. after AppStore install). */
  async reloadExtensions(): Promise<void> {
    this.extensionModules.clear();
    this.extensionsLoaded = false;
    this.loadPromise = null;
    await this.loadExtensions();
    window.dispatchEvent(new CustomEvent(EXTENSIONS_UPDATED_EVENT));
  }

  private authHeaders(): HeadersInit {
    const token = localStorage.getItem('copanel_token');
    return token ? { Authorization: `Bearer ${token}` } : {};
  }

  private async fetchExtensionIndex(): Promise<ExtensionIndexEntry[]> {
    const token = localStorage.getItem('copanel_token');
    if (token) {
      try {
        const res = await fetch('/api/platform/extensions', {
          headers: this.authHeaders(),
          cache: 'no-store',
        });
        if (res.ok) {
          const body = await res.json();
          const data = body?.data ?? body;
          if (Array.isArray(data?.extensions)) {
            return data.extensions.map((e: ExtensionIndexEntry & { id?: string }) => ({
              ...e,
              id: e.id || (e as { name?: string }).name || '',
            }));
          }
        }
      } catch {
        // fall through to static index
      }
    }

    const res = await fetch('/extensions/index.json', { cache: 'no-store' });
    if (!res.ok) {
      return [];
    }
    const contentType = res.headers.get('content-type') || '';
    if (!contentType.includes('application/json')) {
      return [];
    }
    const body = await res.json();
    return body.extensions || [];
  }

  private async fetchAndRegisterExtensions(): Promise<void> {
    try {
      const entries = await this.fetchExtensionIndex();
      for (const entry of entries) {
        if (!entry?.id) continue;
        try {
          const manifestUrl = entry.manifest_url || `/extensions/${entry.id}/manifest.json`;
          const moduleUrl = entry.module_url || `/extensions/${entry.id}/module.js`;
          const manifestRes = await fetch(manifestUrl, { cache: 'no-store' });
          if (!manifestRes.ok) continue;
          const manifest: ExtensionManifest = await manifestRes.json();
          if (!manifest.path || !manifest.name) {
            console.warn(`Extension ${entry.id} manifest missing name or path`);
            continue;
          }
          const version = encodeURIComponent(String(manifest.version || ''));
          const bust = version ? `${moduleUrl}${moduleUrl.includes('?') ? '&' : '?'}v=${version}` : moduleUrl;
          const mod = await import(/* @vite-ignore */ bust);
          const component = mod.default || mod;
          if (typeof component !== 'function' && typeof component !== 'object') {
            console.warn(`Extension ${entry.id} has no default export`);
            continue;
          }
          mountExtensionStylesheet(entry.id, moduleUrl);
          this.registerExtension({ ...manifest, id: manifest.id || entry.id }, component);
        } catch (err) {
          console.error(`Failed to load extension ${entry.id}:`, err);
        }
      }
    } catch (err) {
      console.warn('Extension index not available:', err);
    } finally {
      this.extensionsLoaded = true;
    }
  }

  getAll(): ModuleConfig[] {
    return this.mergedModules();
  }

  getByName(name: string): ModuleConfig | undefined {
    const key = name.toLowerCase();
    for (const module of this.mergedModules()) {
      if (module.name.toLowerCase() === key) return module;
    }
    return undefined;
  }

  getByPath(path: string): ModuleConfig | undefined {
    for (const module of this.mergedModules()) {
      if (module.path === path) return module;
    }
    return undefined;
  }

  getById(id: string): ModuleConfig | undefined {
    return this.coreModules.get(id) ?? this.extensionModules.get(id);
  }

  exists(name: string): boolean {
    return Boolean(this.getByName(name));
  }

  count(): number {
    return this.mergedModules().length;
  }
}

export const moduleRegistry = new ModuleRegistry();
