import React, { useEffect, useState } from 'react';
import {
  StyleSheet,
  Text,
  View,
  TextInput,
  TouchableOpacity,
  ScrollView,
  Image,
  ActivityIndicator,
  Modal,
  Alert,
  Platform,
  NativeModules,
  FlatList,
} from 'react-native';
import type { StyleProp, ViewStyle } from 'react-native';
import { SafeAreaProvider, SafeAreaView } from 'react-native-safe-area-context';
import { StatusBar } from 'expo-status-bar';
import { Ionicons, MaterialCommunityIcons, Feather } from '@expo/vector-icons';
import Constants from 'expo-constants';
import * as Clipboard from 'expo-clipboard';
import * as FileSystem from 'expo-file-system/legacy';
import { Directory, File } from 'expo-file-system';
import { useVideoPlayer, VideoView } from 'expo-video';
import * as VideoThumbnails from 'expo-video-thumbnails';

// Default API endpoint: EXPO_PUBLIC_API_URL (for public builds), else Metro host, else emulator localhost.
function resolveDefaultApi(): string {
  const envUrl = process.env.EXPO_PUBLIC_API_URL?.trim().replace(/\/+$/, '');
  if (envUrl) return envUrl;

  const hostUri = Constants.expoConfig?.hostUri ?? Constants.expoGoConfig?.debuggerHost;
  const metroHost = hostUri?.replace(/^[a-z]+:\/\//i, '').split(':')[0];
  if (metroHost) return `http://${metroHost}:8000`;

  const scriptURL: string | undefined = NativeModules.SourceCode?.scriptURL;
  const scriptHost = scriptURL?.match(/^https?:\/\/([^/:]+)/)?.[1];
  if (scriptHost) return `http://${scriptHost}:8000`;

  return Platform.OS === 'android' ? 'http://10.0.2.2:8000' : 'http://localhost:8000';
}

const DEFAULT_API = resolveDefaultApi();

const API_BASE_PREF = `${FileSystem.documentDirectory}api_base_v1.txt`;
const DOWNLOAD_DIR_PREF = `${FileSystem.documentDirectory}download_dir_v2.txt`;

function normalizeApiUrl(raw: string): string {
  const trimmed = raw.trim().replace(/\/+$/, '');
  if (!trimmed) return '';
  if (/^https?:\/\//i.test(trimmed)) return trimmed;
  const isLocal = /^(localhost|127\.|10\.|192\.168\.|172\.(1[6-9]|2\d|3[01])\.)/i.test(trimmed);
  return `${isLocal ? 'http' : 'https'}://${trimmed}`;
}

// Android blocks granting the Download root via SAF (API 30+), but subfolders are allowed.
const SAF_DEFAULT_DIR =
  'content://com.android.externalstorage.documents/tree/primary:Download/document/primary:Download%2FSocialGrab';

const IMAGE_EXTS = ['jpg', 'jpeg', 'png', 'webp', 'gif', 'heic', 'avif'];
const VIDEO_EXTS = ['mp4', 'webm', 'mov', 'm4v', 'mkv'];

interface SavedFile {
  uri: string;
  name: string;
  size: number;
  modified: number;
  type: 'image' | 'video';
}

function formatBytes(bytes: number): string {
  if (!bytes) return '';
  const units = ['B', 'KB', 'MB', 'GB'];
  let value = bytes;
  let unit = 0;
  while (value >= 1024 && unit < units.length - 1) {
    value /= 1024;
    unit += 1;
  }
  return `${value >= 10 || unit === 0 ? Math.round(value) : value.toFixed(1)} ${units[unit]}`;
}

function formatSavedDate(ms: number): string {
  if (!ms) return '';
  const d = new Date(ms);
  const pad = (n: number) => String(n).padStart(2, '0');
  return `${pad(d.getDate())}/${pad(d.getMonth() + 1)} ${pad(d.getHours())}:${pad(d.getMinutes())}`;
}

function showFolderPickerHelp(): Promise<void> {
  if (Platform.OS !== 'android') return Promise.resolve();
  return new Promise(resolve => {
    Alert.alert(
      'Save into Download/SocialGrab',
      'Android does not let apps select the Download folder itself.\n\nIn the next screen, open Download and create or select the "SocialGrab" folder, then tap "USE THIS FOLDER".',
      [{ text: 'Continue', onPress: () => resolve() }],
      { cancelable: false }
    );
  });
}

async function pickDownloadDirectory(): Promise<Directory | null> {
  try {
    const initialUri = Platform.OS === 'android' ? SAF_DEFAULT_DIR : undefined;
    await showFolderPickerHelp();
    const dir = await Directory.pickDirectoryAsync(initialUri);
    await FileSystem.writeAsStringAsync(DOWNLOAD_DIR_PREF, dir.uri).catch(() => {});
    return dir;
  } catch {
    return null;
  }
}

async function getStoredDownloadDirectory(): Promise<Directory | null> {
  try {
    const saved = (await FileSystem.readAsStringAsync(DOWNLOAD_DIR_PREF)).trim();
    if (saved) {
      const dir = new Directory(saved);
      if (dir.exists) return dir;
    }
  } catch {}
  return null;
}

async function getDownloadDirectory(): Promise<Directory | null> {
  return (await getStoredDownloadDirectory()) ?? pickDownloadDirectory();
}

async function saveMediaToDownloads(localUri: string, filename: string): Promise<void> {
  let dir = await getDownloadDirectory();
  if (!dir) {
    Alert.alert(
      'Download folder not selected',
      'Choose the SocialGrab folder inside Download to save your media.'
    );
    return;
  }

  try {
    // Copy into the folder (not onto a pre-created file); overwrite replaces duplicates.
    await new File(localUri).copy(dir, { overwrite: true });
  } catch {
    // Stored permission may have been revoked; pick the folder again once.
    await FileSystem.deleteAsync(DOWNLOAD_DIR_PREF, { idempotent: true }).catch(() => {});
    dir = await pickDownloadDirectory();
    if (!dir) {
      Alert.alert('Could not save', 'The download folder is no longer accessible.');
      return;
    }
    await new File(localUri).copy(dir, { overwrite: true });
  }
  Alert.alert('Saved!', `${filename}\n\nLocation: ${dir.name}`);
}

function VideoPreview({ uri, style }: { uri: string; style?: StyleProp<ViewStyle> }) {
  const player = useVideoPlayer(uri, p => {
    p.loop = false;
    p.play();
  });
  return (
    <VideoView
      style={style ?? styles.modalImage}
      player={player}
      contentFit="contain"
      fullscreenOptions={{ enable: true }}
    />
  );
}

interface MediaItem {
  index?: number;
  id?: string;
  type: 'image' | 'video';
  ext?: string;
  title?: string;
  thumbnail?: string;
  preview_url?: string;
  direct_url?: string;
  resolution?: string;
  filesize?: number;
  filesize_formatted?: string;
  filename?: string;
}

interface FormatCodec {
  id: string;
  label: string;
  format_id: string;
  size?: number;
  size_formatted?: string;
  compatible?: boolean;
}

interface FormatGroup {
  height: number;
  label: string;
  codecs: FormatCodec[];
}

interface InspectData {
  id?: string;
  url: string;
  platform: 'youtube' | 'instagram' | 'facebook' | 'tiktok' | 'threads' | 'twitter' | 'other';
  title?: string;
  thumbnail?: string;
  duration?: number;
  has_av1?: boolean;
  has_vp9?: boolean;
  is_image_only?: boolean;
  uploader?: string;
  is_carousel?: boolean;
  count: number;
  available_resolutions?: string[];
  formats?: FormatGroup[];
  defaults?: { height: number; codec: string };
  items: MediaItem[];
}

const CODEC_API: Record<string, 'h264' | 'vp09' | 'av01'> = {
  h264: 'h264',
  vp9: 'vp09',
  av1: 'av01',
};

/** H.264 plays everywhere up to 1080p; above that only AV1/VP9 exist, and AV1 is the smaller one. */
function preferredCodec(group: FormatGroup, current?: string | null): string | null {
  if (current && group.codecs.some(codec => codec.id === current)) return current;
  const order = group.height <= 1080 ? ['h264', 'av1', 'vp9'] : ['av1', 'vp9', 'h264'];
  return order.find(id => group.codecs.some(codec => codec.id === id)) ?? group.codecs[0]?.id ?? null;
}

export default function App() {
  const [url, setUrl] = useState('');
  const [apiBase, setApiBase] = useState(DEFAULT_API);

  const [settingsOpen, setSettingsOpen] = useState(false);
  const [apiDraft, setApiDraft] = useState(DEFAULT_API);
  const [testingConn, setTestingConn] = useState(false);
  const [connStatus, setConnStatus] = useState<{ ok: boolean; text: string } | null>(null);

  useEffect(() => {
    let active = true;
    FileSystem.readAsStringAsync(API_BASE_PREF)
      .then(saved => {
        const normalized = normalizeApiUrl(saved);
        if (active && normalized) {
          setApiBase(normalized);
          setApiDraft(normalized);
        }
      })
      .catch(() => {});
    return () => {
      active = false;
    };
  }, []);

  const [loading, setLoading] = useState(false);
  const [loadingText, setLoadingText] = useState('');
  const [error, setError] = useState<string | null>(null);

  const [postData, setPostData] = useState<InspectData | null>(null);
  const [selectedIndices, setSelectedIndices] = useState<Set<number>>(new Set());

  // YouTube format selection (filled from the inspected video's real renditions)
  const [selectedHeight, setSelectedHeight] = useState<number | null>(null);
  const [selectedCodecId, setSelectedCodecId] = useState<string | null>(null);
  const [codecPickedManually, setCodecPickedManually] = useState(false);

  // Lightbox
  const [activeItem, setActiveItem] = useState<MediaItem | null>(null);
  const [downloadingIndices, setDownloadingIndices] = useState<Set<number>>(new Set());
  const [zipLoading, setZipLoading] = useState(false);

  // Saved items browser
  const [savedOpen, setSavedOpen] = useState(false);
  const [savedTab, setSavedTab] = useState<'pictures' | 'videos'>('pictures');
  const [savedFiles, setSavedFiles] = useState<SavedFile[]>([]);
  const [savedThumbs, setSavedThumbs] = useState<Record<string, string>>({});
  const [savedLoading, setSavedLoading] = useState(false);
  const [savedFolder, setSavedFolder] = useState('');
  const [savedPreview, setSavedPreview] = useState<SavedFile | null>(null);

  function detectPlatform(rawUrl: string): InspectData['platform'] {
    if (!rawUrl) return 'other';
    const candidate = rawUrl.trim();
    let host: string;
    try {
      host = new URL(/^[a-z][a-z0-9+.-]*:\/\//i.test(candidate) ? candidate : `https://${candidate}`).hostname.toLowerCase();
    } catch {
      return 'other';
    }
    const matches = (...domains: string[]) => domains.some(d => host === d || host.endsWith(`.${d}`));
    if (matches('youtube.com', 'youtu.be')) return 'youtube';
    if (matches('instagram.com')) return 'instagram';
    if (matches('facebook.com', 'fb.watch')) return 'facebook';
    if (matches('tiktok.com')) return 'tiktok';
    if (matches('threads.net', 'threads.com')) return 'threads';
    if (matches('twitter.com', 'x.com')) return 'twitter';
    return 'other';
  }

  const currentPlatform = detectPlatform(url);

  // Everything below is derived from the loaded inspection result, so the UI can stay hidden until data exists.
  const youtubeFormats: FormatGroup[] =
    postData?.platform === 'youtube' ? postData.formats ?? [] : [];
  const activeFormat =
    youtubeFormats.find(group => group.height === selectedHeight) ?? youtubeFormats[0] ?? null;
  const activeCodec =
    activeFormat?.codecs.find(codec => codec.id === selectedCodecId) ?? activeFormat?.codecs[0] ?? null;
  const hasFormatOptions = youtubeFormats.length > 0 && !!activeFormat;

  async function pasteFromClipboard() {
    try {
      const text = await Clipboard.getStringAsync();
      if (text) {
        setUrl(text.trim());
        setError(null);
      }
    } catch {
      Alert.alert('Clipboard', 'Could not read from clipboard');
    }
  }

  async function inspectUrl() {
    const targetUrl = url.trim();
    if (!targetUrl) {
      setError('Please paste a link first (YouTube, TikTok, Instagram, Threads, X, Facebook)');
      return;
    }

    setError(null);
    setPostData(null);
    setSelectedHeight(null);
    setSelectedCodecId(null);
    setCodecPickedManually(false);
    setLoading(true);
    setLoadingText(
      currentPlatform === 'youtube'
        ? 'Inspecting YouTube stream resolutions...'
        : 'Analyzing post & generating media...'
    );

    try {
      const res = await fetch(`${apiBase}/api/media/inspect`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ url: targetUrl }),
      });

      if (!res.ok) {
        const errJson = await res.json().catch(() => ({}));
        throw new Error(errJson.detail || `Server returned ${res.status}`);
      }

      const data: InspectData = await res.json();
      data.url = data.url || targetUrl;
      data.platform = data.platform || currentPlatform;
      data.count = data.count || (data.items ? data.items.length : 1);

      setPostData(data);
      // Select all by default
      setSelectedIndices(new Set(data.items.map((_, i) => i)));

      // Pre-select the backend's recommended rendition (1080p H.264 when available).
      const groups = data.formats ?? [];
      const preset = data.defaults;
      const group = groups.find(g => g.height === preset?.height) ?? groups[0] ?? null;
      setSelectedHeight(group?.height ?? null);
      setSelectedCodecId(
        group
          ? preset && group.codecs.some(codec => codec.id === preset.codec)
            ? preset.codec
            : preferredCodec(group)
          : null
      );
    } catch (e: any) {
      setError(
        `${e.message || 'Failed to inspect link'} — server: ${apiBase}`
      );
    } finally {
      setLoading(false);
    }
  }

  function toggleItem(index: number) {
    const next = new Set(selectedIndices);
    if (next.has(index)) {
      next.delete(index);
    } else {
      next.add(index);
    }
    setSelectedIndices(next);
  }

  function toggleSelectAll() {
    if (!postData) return;
    if (selectedIndices.size === postData.items.length) {
      setSelectedIndices(new Set());
    } else {
      setSelectedIndices(new Set(postData.items.map((_, i) => i)));
    }
  }

  async function loadSavedItems() {
    setSavedLoading(true);
    try {
      const dir = await getStoredDownloadDirectory();
      setSavedFolder(dir?.name || '');
      if (!dir) {
        setSavedFiles([]);
        return;
      }

      const found: SavedFile[] = [];
      for (const entry of dir.list()) {
        if (!(entry instanceof File)) continue;
        const ext = (entry.name.split('.').pop() || '').toLowerCase();
        const type = IMAGE_EXTS.includes(ext) ? 'image' : VIDEO_EXTS.includes(ext) ? 'video' : null;
        if (!type) continue;
        let size = 0;
        let modified = 0;
        try {
          size = entry.size;
        } catch {}
        try {
          modified = entry.lastModified ?? 0;
        } catch {}
        found.push({ uri: entry.uri, name: entry.name, size, modified, type });
      }

      found.sort((a, b) => b.modified - a.modified);
      setSavedFiles(found);
      setSavedThumbs({});
      found.filter(file => file.type === 'video').forEach(file => generateVideoThumb(file));
    } catch {
      Alert.alert('Saved Items', 'Could not read the saved folder.');
    } finally {
      setSavedLoading(false);
    }
  }

  async function generateVideoThumb(file: SavedFile) {
    try {
      const { uri } = await VideoThumbnails.getThumbnailAsync(file.uri, { time: 1000 });
      setSavedThumbs(prev => ({ ...prev, [file.uri]: uri }));
    } catch {}
  }

  function openSavedItems() {
    setSavedOpen(true);
    loadSavedItems();
  }

  function openSettings() {
    setApiDraft(apiBase);
    setConnStatus(null);
    setSettingsOpen(true);
  }

  async function testServerConnection() {
    const target = normalizeApiUrl(apiDraft);
    if (!target) {
      setConnStatus({ ok: false, text: 'Enter a valid server URL first.' });
      return;
    }
    setTestingConn(true);
    setConnStatus(null);
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), 8000);
    try {
      const started = Date.now();
      const res = await fetch(`${target}/api/health`, { signal: controller.signal });
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      const ms = Date.now() - started;
      setConnStatus({ ok: true, text: `Connected (${ms} ms)` });
    } catch (e: any) {
      const msg = e?.name === 'AbortError' ? 'Timed out after 8s' : e?.message || 'Unreachable';
      setConnStatus({ ok: false, text: `Could not reach ${target} (${msg})` });
    } finally {
      clearTimeout(timer);
      setTestingConn(false);
    }
  }

  async function saveSettings() {
    const target = normalizeApiUrl(apiDraft);
    if (!target) {
      Alert.alert('Invalid URL', 'Enter your backend URL (e.g. https://your-app.onrender.com).');
      return;
    }
    setApiBase(target);
    setApiDraft(target);
    setError(null);
    await FileSystem.writeAsStringAsync(API_BASE_PREF, target).catch(() => {});
    setSettingsOpen(false);
  }

  async function resetSettings() {
    setApiBase(DEFAULT_API);
    setApiDraft(DEFAULT_API);
    setConnStatus(null);
    setError(null);
    await FileSystem.deleteAsync(API_BASE_PREF, { idempotent: true }).catch(() => {});
  }

  function closeSavedItems() {
    setSavedPreview(null);
    setSavedOpen(false);
  }

  async function downloadSingle(item: MediaItem, index: number) {
    if (!postData) return;
    setDownloadingIndices(prev => new Set(prev).add(index));

    const isVideo = item.type === 'video';
    const itemNum = item.index || (index + 1);
    const ext = item.ext || (isVideo ? 'mp4' : 'jpg');
    const filename = item.filename || `${postData.platform}_${postData.id || 'item'}_${itemNum}.${ext}`;
    const localUri = `${FileSystem.documentDirectory}${filename}`;

    try {
      let downloadRes;
      if (item.direct_url && !isVideo) {
        const qs = `url=${encodeURIComponent(item.direct_url)}&filename=${encodeURIComponent(filename)}`;
        downloadRes = await FileSystem.downloadAsync(`${apiBase}/api/download-direct?${qs}`, localUri);
      } else {
        // Let the backend merge/transcode the media; proxying preview_url would save the thumbnail.
        const params = new URLSearchParams({
          url: postData.url,
          media_type: isVideo ? 'video' : 'images',
          codec_pref: CODEC_API[activeCodec?.id ?? ''] ?? 'h264',
          max_height: String(activeFormat?.height ?? 1080),
        });
        if (postData.is_carousel) params.set('item', String(itemNum));
        if (postData.platform === 'youtube' && activeCodec?.format_id) {
          params.set('format_id', activeCodec.format_id);
        }
        downloadRes = await FileSystem.downloadAsync(
          `${apiBase}/api/media/download?${params.toString()}`,
          localUri
        );
      }
      if (downloadRes.status !== 200) {
        throw new Error(`Download failed (HTTP ${downloadRes.status})`);
      }
      await saveMediaToDownloads(downloadRes.uri, filename);
    } catch (e: any) {
      Alert.alert('Download Error', e.message || 'Failed to download file');
    } finally {
      await FileSystem.deleteAsync(localUri, { idempotent: true }).catch(() => {});
      setDownloadingIndices(prev => {
        const next = new Set(prev);
        next.delete(index);
        return next;
      });
    }
  }

  async function downloadBatch() {
    if (!postData || selectedIndices.size === 0) return;
    const indices = Array.from(selectedIndices);
    for (const idx of indices) {
      const item = postData.items[idx];
      if (item) {
        await downloadSingle(item, idx);
      }
    }
  }

  async function downloadZip() {
    if (!postData || selectedIndices.size === 0 || zipLoading) return;

    const orderedIndices = Array.from(selectedIndices).sort((a, b) => a - b);
    const selectedItems = orderedIndices.map(idx => postData.items[idx]);
    const indices = orderedIndices.map(idx => postData.items[idx]?.index || idx + 1);
    const hasVideo = selectedItems.some(item => item?.type === 'video');
    const filename = `SocialGrab_${postData.platform}_${postData.id || 'items'}_${indices.length}.zip`;
    const localUri = `${FileSystem.documentDirectory}${filename}`;
    const params = new URLSearchParams({
      url: postData.url,
      media_type: hasVideo ? 'video' : 'images',
      codec_pref: CODEC_API[activeCodec?.id ?? ''] ?? 'h264',
      max_height: String(activeFormat?.height ?? 1080),
    });
    if (postData.platform === 'youtube' && activeCodec?.format_id) {
      params.set('format_id', activeCodec.format_id);
    }
    indices.forEach(idx => params.append('items', String(idx)));

    setZipLoading(true);
    try {
      const downloadRes = await FileSystem.downloadAsync(
        `${apiBase}/api/download-zip?${params.toString()}`,
        localUri
      );
      if (downloadRes.status !== 200) {
        throw new Error(`ZIP failed (HTTP ${downloadRes.status})`);
      }
      await saveMediaToDownloads(downloadRes.uri, filename);
    } catch (e: any) {
      Alert.alert('ZIP Error', e.message || 'Failed to create ZIP');
    } finally {
      await FileSystem.deleteAsync(localUri, { idempotent: true }).catch(() => {});
      setZipLoading(false);
    }
  }

  const savedPictures = savedFiles.filter(file => file.type === 'image');
  const savedVideos = savedFiles.filter(file => file.type === 'video');
  const visibleSaved = savedTab === 'pictures' ? savedPictures : savedVideos;

  return (
    <SafeAreaProvider>
      <SafeAreaView style={styles.safeContainer}>
        <StatusBar style="light" />

      {/* Header */}
      <View style={styles.header}>
        <View style={styles.brandRow}>
          <View style={styles.brandIcon}>
            <Feather name="download-cloud" size={24} color="#ffffff" />
          </View>
          <View>
            <Text style={styles.brandTitle}>SocialGrab</Text>
            <View style={styles.brandIcons}>
              <Ionicons name="logo-facebook" size={14} color="#1877f2" />
              <Ionicons name="logo-youtube" size={14} color="#ff0033" />
              <Ionicons name="logo-instagram" size={14} color="#f43f5e" />
              <Ionicons name="logo-tiktok" size={13} color="#00f2fe" />
              <MaterialCommunityIcons name="twitter" size={14} color="#ffffff" />
              <MaterialCommunityIcons name="at" size={14} color="#ffffff" />
            </View>
          </View>
        </View>

        <View style={styles.headerRight}>
          <TouchableOpacity
            style={styles.headerBtn}
            onPress={openSavedItems}
            accessibilityLabel="Saved Items"
          >
            <Ionicons name="images-outline" size={20} color="#a78bfa" />
          </TouchableOpacity>
          <TouchableOpacity
            style={styles.headerBtn}
            onPress={openSettings}
            accessibilityLabel="Server Settings"
          >
            <Ionicons name="settings-outline" size={20} color="#a78bfa" />
          </TouchableOpacity>
        </View>
      </View>

      <ScrollView contentContainerStyle={styles.scrollContent} keyboardShouldPersistTaps="handled">
        {/* Input Card */}
        <View style={styles.inputCard}>
          <View style={styles.inputWrapper}>
            <Feather name="link" size={18} color="#64748b" style={styles.inputIcon} />
            <TextInput
              style={styles.urlInput}
              placeholder="Paste social media link..."
              placeholderTextColor="#64748b"
              value={url}
              onChangeText={t => {
                setUrl(t);
                setError(null);
              }}
              autoCapitalize="none"
              autoCorrect={false}
            />
            {url.length > 0 && (
              <TouchableOpacity
                style={styles.actionIconBtn}
                onPress={() => {
                  setUrl('');
                  setPostData(null);
                  setError(null);
                  setSelectedHeight(null);
                  setSelectedCodecId(null);
                  setCodecPickedManually(false);
                }}
              >
                <Feather name="x" size={18} color="#94a3b8" />
              </TouchableOpacity>
            )}
            <TouchableOpacity style={styles.actionIconBtn} onPress={pasteFromClipboard}>
              <Feather name="clipboard" size={18} color="#a78bfa" />
            </TouchableOpacity>
          </View>

          {/* Run Button */}
          <TouchableOpacity
            style={[styles.runBtn, loading && styles.runBtnDisabled]}
            disabled={loading}
            onPress={inspectUrl}
          >
            {loading ? (
              <ActivityIndicator color="#ffffff" size="small" />
            ) : (
              <>
                <Ionicons name="play" size={18} color="#ffffff" />
                <Text style={styles.runBtnText}>Run</Text>
              </>
            )}
          </TouchableOpacity>

          {/* Error Banner */}
          {error && (
            <View style={styles.errorBanner}>
              <Feather name="alert-circle" size={18} color="#fca5a5" />
              <View style={styles.errorBody}>
                <Text style={styles.errorText}>{error}</Text>
                {error.includes('server:') && (
                  <TouchableOpacity onPress={openSettings} style={styles.errorActionBtn}>
                    <Text style={styles.errorActionText}>Change Server URL</Text>
                  </TouchableOpacity>
                )}
              </View>
            </View>
          )}

          {/* Loading Banner */}
          {loading && (
            <View style={styles.loadingBanner}>
              <ActivityIndicator color="#8b5cf6" size="small" />
              <Text style={styles.loadingBannerText}>{loadingText}</Text>
            </View>
          )}

          {/* YouTube format options — rendered only after a real YouTube inspection returns renditions */}
          {hasFormatOptions && activeFormat && (
            <View style={styles.ytOptionsPanel}>
              <View style={styles.ytHeaderRow}>
                <Text style={styles.ytTitle}>Quality</Text>
                {!!activeCodec?.size_formatted && (
                  <Text style={styles.ytSize}>≈ {activeCodec.size_formatted}</Text>
                )}
              </View>

              {youtubeFormats.length > 1 ? (
                <View style={styles.optionRow}>
                  {youtubeFormats.map(group => (
                    <TouchableOpacity
                      key={group.height}
                      style={[
                        styles.optBtn,
                        activeFormat.height === group.height && styles.optBtnActive,
                      ]}
                      onPress={() => {
                        setSelectedHeight(group.height);
                        setSelectedCodecId(
                          preferredCodec(group, codecPickedManually ? selectedCodecId : null)
                        );
                      }}
                    >
                      <Text
                        style={[
                          styles.optBtnText,
                          activeFormat.height === group.height && styles.optBtnTextActive,
                        ]}
                      >
                        {group.label}
                      </Text>
                    </TouchableOpacity>
                  ))}
                </View>
              ) : (
                <Text style={styles.ytSingle}>Best available: {activeFormat.label}</Text>
              )}

              {activeFormat.codecs.length > 1 && (
                <View style={styles.optionRow}>
                  <Text style={styles.optionLabel}>Codec</Text>
                  {activeFormat.codecs.map(codec => (
                    <TouchableOpacity
                      key={codec.id}
                      style={[styles.optBtn, activeCodec?.id === codec.id && styles.optBtnActive]}
                      onPress={() => {
                        setSelectedCodecId(codec.id);
                        setCodecPickedManually(true);
                      }}
                    >
                      <Text
                        style={[
                          styles.optBtnText,
                          activeCodec?.id === codec.id && styles.optBtnTextActive,
                        ]}
                      >
                        {codec.label}
                      </Text>
                    </TouchableOpacity>
                  ))}
                </View>
              )}

              {(activeFormat.height > 1080 || activeCodec?.id !== 'h264') && (
                <Text style={styles.ytHint}>
                  H.264 plays everywhere. AV1/VP9 are smaller but need VLC, Chrome, Edge or a newer phone.
                </Text>
              )}
            </View>
          )}
        </View>

        {/* Post Preview Section */}
        {postData && (
          <View style={styles.postSection}>
            <View style={styles.postCard}>
              <View style={styles.postHeader}>
                <View style={styles.postMeta}>
                  <Text style={styles.postTitle} numberOfLines={1}>
                    {postData.title || 'Media Item'}
                  </Text>
                  <Text style={styles.postAuthor}>
                    {postData.uploader ? `@${postData.uploader} • ` : ''}
                    {postData.count} item{postData.count > 1 ? 's' : ''}
                  </Text>
                </View>
              </View>

              {/* Action Toolbar */}
              <View style={styles.toolbar}>
                <TouchableOpacity style={styles.selectToggle} onPress={toggleSelectAll}>
                  <Ionicons
                    name={
                      selectedIndices.size === postData.items.length
                        ? 'checkbox'
                        : 'square-outline'
                    }
                    size={22}
                    color="#8b5cf6"
                  />
                  <Text style={styles.selectToggleText}>Select All</Text>
                </TouchableOpacity>
              </View>

              <View style={styles.actionsRow}>
                <TouchableOpacity
                  style={[
                    styles.batchBtn,
                    styles.actionBtn,
                    selectedIndices.size === 0 && styles.batchBtnDisabled,
                  ]}
                  disabled={selectedIndices.size === 0}
                  onPress={downloadBatch}
                >
                  <Ionicons name="download-outline" size={18} color="#ffffff" />
                  <Text style={styles.batchBtnText} numberOfLines={1}>
                    Save Selected ({selectedIndices.size})
                  </Text>
                </TouchableOpacity>

                <TouchableOpacity
                  style={[
                    styles.zipBtn,
                    styles.actionBtn,
                    (selectedIndices.size === 0 || zipLoading) && styles.batchBtnDisabled,
                  ]}
                  disabled={selectedIndices.size === 0 || zipLoading}
                  onPress={downloadZip}
                >
                  {zipLoading ? (
                    <ActivityIndicator size="small" color="#ffffff" />
                  ) : (
                    <Ionicons name="archive-outline" size={18} color="#ffffff" />
                  )}
                  <Text style={styles.batchBtnText} numberOfLines={1}>
                    {zipLoading ? 'Creating ZIP...' : 'Save as ZIP'}
                  </Text>
                </TouchableOpacity>
              </View>

              {/* Media Items Grid */}
              <View style={styles.grid}>
                {postData.items.map((item, index) => {
                  const isSelected = selectedIndices.has(index);
                  const isDownloading = downloadingIndices.has(index);
                  const thumb =
                    item.thumbnail ||
                    (item.type === 'image' ? item.preview_url : '') ||
                    postData.thumbnail ||
                    '';
                  const imgUri = thumb.startsWith('http')
                    ? `${apiBase}/api/proxy?url=${encodeURIComponent(thumb)}`
                    : thumb;

  return (
                    <View key={index} style={[styles.card, isSelected && styles.cardSelected]}>
                      {/* Checkbox overlay */}
                      <TouchableOpacity
                        style={styles.cardCheck}
                        onPress={() => toggleItem(index)}
                      >
                        <Ionicons
                          name={isSelected ? 'checkbox' : 'square-outline'}
                          size={22}
                          color={isSelected ? '#8b5cf6' : '#ffffff'}
                        />
                      </TouchableOpacity>

                      {/* Thumbnail container */}
                      <TouchableOpacity
                        style={styles.thumbContainer}
                        onPress={() => setActiveItem(item)}
                      >
                        <Image source={{ uri: imgUri }} style={styles.thumbImage} resizeMode="cover" />
                        {item.type === 'video' && (
                          <View style={styles.playBadge}>
                            <Ionicons name="play" size={24} color="#ffffff" />
                          </View>
                        )}
                        <View
                          style={[
                            styles.typeBadge,
                            item.type === 'video' ? styles.typeBadgeVideo : styles.typeBadgeImage,
                          ]}
                        >
                          <Text style={styles.typeBadgeText}>
                            {item.type.toUpperCase()}
                          </Text>
                        </View>
                      </TouchableOpacity>

                      {/* Card Footer */}
                      <View style={styles.cardFooter}>
                        <View style={styles.cardDetails}>
                          <Text style={styles.resPill}>
                            {postData.platform === 'youtube' && activeFormat
                              ? activeFormat.label
                              : item.resolution || (item.type === 'video' ? 'Video' : 'Photo')}
                          </Text>
                          {postData.platform === 'youtube' && activeCodec?.size_formatted ? (
                            <Text style={styles.sizePill}>≈ {activeCodec.size_formatted}</Text>
                          ) : (
                            !!item.filesize_formatted && (
                              <Text style={styles.sizePill}>{item.filesize_formatted}</Text>
                            )
                          )}
                        </View>

                        <TouchableOpacity
                          style={styles.downloadBtn}
                          onPress={() => downloadSingle(item, index)}
                          disabled={isDownloading}
                        >
                          {isDownloading ? (
                            <ActivityIndicator size="small" color="#ffffff" />
                          ) : (
                            <>
                              <Ionicons name="arrow-down-circle" size={16} color="#ffffff" />
                              <Text style={styles.downloadBtnText}>Save</Text>
                            </>
                          )}
                        </TouchableOpacity>
                      </View>
                    </View>
                  );
                })}
              </View>
            </View>
          </View>
        )}
      </ScrollView>

      {/* Lightbox Modal */}
      {activeItem && (
        <Modal visible={!!activeItem} transparent animationType="fade">
          <View style={styles.modalBackdrop}>
            <View style={styles.modalContent}>
              <View style={styles.modalHeader}>
                <Text style={styles.modalTitle} numberOfLines={1}>
                  {activeItem.type.toUpperCase()} •{' '}
                  {postData?.platform === 'youtube' && activeFormat
                    ? [activeFormat.label, activeCodec?.label].filter(Boolean).join(' · ')
                    : activeItem.resolution || ''}
                </Text>
                <TouchableOpacity onPress={() => setActiveItem(null)}>
                  <Ionicons name="close" size={24} color="#ffffff" />
                </TouchableOpacity>
              </View>
              {activeItem.type === 'video' && activeItem.direct_url ? (
                <VideoPreview
                  uri={
                    postData?.platform === 'youtube'
                      ? `${apiBase}/api/preview?url=${encodeURIComponent(
                          postData.url
                        )}&max_height=${Math.min(activeFormat?.height ?? 720, 1080)}&seconds=12`
                      : `${apiBase}/api/stream?url=${encodeURIComponent(
                          activeItem.direct_url || activeItem.preview_url || ''
                        )}`
                  }
                />
              ) : (
                <Image
                  source={{
                    uri: `${apiBase}/api/proxy?url=${encodeURIComponent(
                      activeItem.thumbnail || activeItem.preview_url || ''
                    )}`,
                  }}
                  style={styles.modalImage}
                  resizeMode="contain"
                />
              )}
              {activeItem.type === 'video' && postData?.platform === 'youtube' && (
                <Text style={styles.modalNote}>
                  12-second preview clip. The download keeps the quality you selected.
                </Text>
              )}
            </View>
          </View>
        </Modal>
      )}

      {/* Saved Items Modal */}
      <Modal visible={savedOpen} animationType="slide" onRequestClose={closeSavedItems}>
        <SafeAreaView style={styles.savedContainer} edges={['top', 'bottom']}>
          <StatusBar style="light" />
          <View style={styles.savedHeader}>
            <TouchableOpacity style={styles.savedIconBtn} onPress={closeSavedItems}>
              <Ionicons name="arrow-back" size={22} color="#e2e8f0" />
            </TouchableOpacity>
            <View style={styles.savedTitleWrap}>
              <Text style={styles.savedTitle}>Saved Items</Text>
              {!!savedFolder && (
                <Text style={styles.savedFolder}>Download/{savedFolder}</Text>
              )}
            </View>
            <View style={styles.savedSpacer} />
          </View>

          <View style={styles.savedTabs}>
            <TouchableOpacity
              style={[styles.savedTab, savedTab === 'pictures' && styles.savedTabActive]}
              onPress={() => setSavedTab('pictures')}
            >
              <Text
                style={[styles.savedTabText, savedTab === 'pictures' && styles.savedTabTextActive]}
              >
                Pictures {savedPictures.length}
              </Text>
            </TouchableOpacity>
            <TouchableOpacity
              style={[styles.savedTab, savedTab === 'videos' && styles.savedTabActive]}
              onPress={() => setSavedTab('videos')}
            >
              <Text
                style={[styles.savedTabText, savedTab === 'videos' && styles.savedTabTextActive]}
              >
                Videos {savedVideos.length}
              </Text>
            </TouchableOpacity>
          </View>

          {savedLoading && savedFiles.length === 0 ? (
            <View style={styles.savedEmpty}>
              <ActivityIndicator color="#a78bfa" />
            </View>
          ) : (
            <FlatList
              data={visibleSaved}
              keyExtractor={item => item.uri}
              contentContainerStyle={styles.savedList}
              refreshing={savedLoading}
              onRefresh={loadSavedItems}
              renderItem={({ item }) => {
                const thumb = item.type === 'image' ? item.uri : savedThumbs[item.uri];
                const meta = [formatBytes(item.size), formatSavedDate(item.modified)]
                  .filter(Boolean)
                  .join(' • ');
                return (
                  <TouchableOpacity
                    style={styles.savedRow}
                    activeOpacity={0.8}
                    onPress={() => setSavedPreview(item)}
                    accessibilityRole="button"
                  >
                    <View style={styles.savedThumbWrap}>
                      {thumb ? (
                        <Image source={{ uri: thumb }} style={styles.savedThumb} resizeMode="cover" />
                      ) : (
                        <View style={styles.savedThumbPlaceholder}>
                          <Ionicons
                            name={item.type === 'video' ? 'videocam-outline' : 'image-outline'}
                            size={24}
                            color="#475569"
                          />
                        </View>
                      )}
                      {item.type === 'video' && (
                        <View style={styles.savedPlayBadge}>
                          <Ionicons name="play" size={10} color="#ffffff" />
                        </View>
                      )}
                    </View>
                    <View style={styles.savedMeta}>
                      <Text style={styles.savedName} numberOfLines={2}>
                        {item.name}
                      </Text>
                      {!!meta && <Text style={styles.savedSub}>{meta}</Text>}
                    </View>
                    <Ionicons name="chevron-forward" size={16} color="#475569" />
                  </TouchableOpacity>
                );
              }}
              ListEmptyComponent={
                <View style={styles.savedEmpty}>
                  <Ionicons name="folder-open-outline" size={40} color="#334155" />
                  <Text style={styles.savedEmptyTitle}>
                    {savedTab === 'pictures' ? 'No saved pictures yet' : 'No saved videos yet'}
                  </Text>
                  <Text style={styles.savedEmptyText}>
                    {savedFolder
                      ? `Files in Download/${savedFolder} will show up here.`
                      : 'Download something first to see it here.'}
                  </Text>
                </View>
              }
            />
          )}
        </SafeAreaView>
      </Modal>

      {/* Saved Item Viewer */}
      <Modal
        visible={!!savedPreview}
        transparent
        animationType="fade"
        onRequestClose={() => setSavedPreview(null)}
      >
        <SafeAreaView style={styles.savedViewerBackdrop} edges={['top', 'bottom']}>
          <View style={styles.savedViewerHeader}>
            <Text style={styles.savedViewerTitle} numberOfLines={1}>
              {savedPreview?.name || ''}
            </Text>
            <TouchableOpacity onPress={() => setSavedPreview(null)}>
              <Ionicons name="close" size={24} color="#ffffff" />
            </TouchableOpacity>
          </View>
          <View style={styles.savedViewerBody}>
            {savedPreview?.type === 'video' ? (
              <VideoPreview uri={savedPreview.uri} style={styles.savedViewerVideo} />
            ) : savedPreview ? (
              <Image
                source={{ uri: savedPreview.uri }}
                style={styles.savedViewerImage}
                resizeMode="contain"
              />
            ) : null}
          </View>
        </SafeAreaView>
      </Modal>

      {/* Server Settings Modal */}
      <Modal
        visible={settingsOpen}
        transparent
        animationType="fade"
        onRequestClose={() => setSettingsOpen(false)}
      >
        <View style={styles.modalBackdrop}>
          <View style={styles.settingsCard}>
            <View style={styles.modalHeader}>
              <Text style={styles.modalTitle}>Backend Server URL</Text>
              <TouchableOpacity onPress={() => setSettingsOpen(false)}>
                <Ionicons name="close" size={22} color="#ffffff" />
              </TouchableOpacity>
            </View>

            <View style={styles.settingsBody}>
              <Text style={styles.settingsHint}>
                Point the app to your hosted SocialGrab server (Render, Railway, VPS, or Cloudflare Tunnel) to use it anywhere outside your LAN.
              </Text>

              <TextInput
                style={styles.settingsInput}
                value={apiDraft}
                onChangeText={t => {
                  setApiDraft(t);
                  setConnStatus(null);
                }}
                placeholder="https://your-server.onrender.com"
                placeholderTextColor="#64748b"
                autoCapitalize="none"
                autoCorrect={false}
                keyboardType="url"
              />

              {connStatus && (
                <View
                  style={[
                    styles.connBadge,
                    connStatus.ok ? styles.connBadgeOk : styles.connBadgeErr,
                  ]}
                >
                  <Ionicons
                    name={connStatus.ok ? 'checkmark-circle' : 'alert-circle'}
                    size={16}
                    color={connStatus.ok ? '#34d399' : '#fca5a5'}
                  />
                  <Text
                    style={[
                      styles.connText,
                      { color: connStatus.ok ? '#6ee7b7' : '#fca5a5' },
                    ]}
                  >
                    {connStatus.text}
                  </Text>
                </View>
              )}

              <View style={styles.settingsActions}>
                <TouchableOpacity
                  style={styles.settingsSecondaryBtn}
                  onPress={testServerConnection}
                  disabled={testingConn}
                >
                  {testingConn ? (
                    <ActivityIndicator size="small" color="#c4b5fd" />
                  ) : (
                    <Text style={styles.settingsSecondaryText}>Test</Text>
                  )}
                </TouchableOpacity>

                <TouchableOpacity style={styles.settingsSecondaryBtn} onPress={resetSettings}>
                  <Text style={styles.settingsSecondaryText}>Reset</Text>
                </TouchableOpacity>

                <TouchableOpacity style={styles.settingsSaveBtn} onPress={saveSettings}>
                  <Text style={styles.settingsSaveText}>Save</Text>
                </TouchableOpacity>
              </View>
            </View>
          </View>
        </View>
      </Modal>
      </SafeAreaView>
    </SafeAreaProvider>
  );
}

const styles = StyleSheet.create({
  safeContainer: {
    flex: 1,
    backgroundColor: '#090913',
  },
  header: {
    flexDirection: 'row',
    alignItems: 'center',
    justifyContent: 'space-between',
    paddingHorizontal: 20,
    paddingTop: 12,
    paddingBottom: 12,
    borderBottomWidth: 1,
    borderBottomColor: 'rgba(255, 255, 255, 0.08)',
  },
  brandRow: {
    flexDirection: 'row',
    alignItems: 'center',
    gap: 12,
  },
  brandIcon: {
    width: 40,
    height: 40,
    borderRadius: 10,
    backgroundColor: '#7c3aed',
    alignItems: 'center',
    justifyContent: 'center',
  },
  brandTitle: {
    fontSize: 22,
    fontWeight: '800',
    color: '#ffffff',
  },
  headerRight: {
    flexDirection: 'row',
    alignItems: 'center',
    gap: 8,
  },
  headerBtn: {
    padding: 8,
    borderRadius: 8,
    backgroundColor: 'rgba(139, 92, 246, 0.15)',
  },
  scrollContent: {
    padding: 16,
    paddingBottom: 60,
  },
  brandIcons: {
    flexDirection: 'row',
    alignItems: 'center',
    gap: 9,
    marginTop: 5,
  },
  inputCard: {
    backgroundColor: 'rgba(20, 16, 42, 0.85)',
    borderRadius: 20,
    padding: 18,
    borderWidth: 1,
    borderColor: 'rgba(255, 255, 255, 0.08)',
    gap: 14,
  },
  inputWrapper: {
    flexDirection: 'row',
    alignItems: 'center',
    backgroundColor: 'rgba(14, 12, 30, 0.9)',
    borderWidth: 1.5,
    borderColor: 'rgba(255, 255, 255, 0.08)',
    borderRadius: 12,
    paddingHorizontal: 12,
  },
  inputIcon: {
    marginRight: 8,
  },
  urlInput: {
    flex: 1,
    height: 48,
    color: '#ffffff',
    fontSize: 14,
  },
  actionIconBtn: {
    padding: 6,
  },
  ytOptionsPanel: {
    backgroundColor: 'rgba(14, 12, 30, 0.95)',
    padding: 12,
    borderRadius: 12,
    borderWidth: 1,
    borderColor: 'rgba(139, 92, 246, 0.3)',
    gap: 10,
  },
  ytHeaderRow: {
    flexDirection: 'row',
    alignItems: 'center',
    justifyContent: 'space-between',
  },
  ytSize: {
    fontSize: 12,
    color: '#a78bfa',
    fontWeight: '700',
  },
  ytSingle: {
    fontSize: 12,
    color: '#94a3b8',
    fontWeight: '600',
  },
  ytHint: {
    fontSize: 11,
    lineHeight: 16,
    color: '#64748b',
  },
  ytTitle: {
    fontSize: 13,
    fontWeight: '700',
    color: '#e2e8f0',
  },
  optionRow: {
    flexDirection: 'row',
    alignItems: 'center',
    gap: 8,
    flexWrap: 'wrap',
  },
  optionLabel: {
    fontSize: 12,
    color: '#94a3b8',
    fontWeight: '600',
    width: 55,
  },
  optBtn: {
    paddingVertical: 5,
    paddingHorizontal: 10,
    borderRadius: 6,
    backgroundColor: 'rgba(255, 255, 255, 0.08)',
  },
  optBtnActive: {
    backgroundColor: '#8b5cf6',
  },
  optBtnText: {
    fontSize: 12,
    color: '#94a3b8',
    fontWeight: '600',
  },
  optBtnTextActive: {
    color: '#ffffff',
  },
  runBtn: {
    flexDirection: 'row',
    alignItems: 'center',
    justifyContent: 'center',
    backgroundColor: '#8b5cf6',
    paddingVertical: 14,
    borderRadius: 12,
    gap: 8,
  },
  runBtnDisabled: {
    opacity: 0.6,
  },
  runBtnText: {
    color: '#ffffff',
    fontSize: 16,
    fontWeight: '700',
  },
  errorBanner: {
    flexDirection: 'row',
    alignItems: 'center',
    backgroundColor: 'rgba(239, 68, 68, 0.15)',
    padding: 12,
    borderRadius: 10,
    borderWidth: 1,
    borderColor: 'rgba(239, 68, 68, 0.3)',
    gap: 10,
  },
  errorBody: {
    flex: 1,
    gap: 6,
  },
  errorText: {
    color: '#fca5a5',
    fontSize: 13,
  },
  errorActionBtn: {
    alignSelf: 'flex-start',
    paddingVertical: 4,
    paddingHorizontal: 10,
    borderRadius: 6,
    backgroundColor: 'rgba(139, 92, 246, 0.25)',
    borderWidth: 1,
    borderColor: 'rgba(167, 139, 250, 0.45)',
  },
  errorActionText: {
    color: '#ddd6fe',
    fontSize: 12,
    fontWeight: '700',
  },
  settingsCard: {
    width: '100%',
    backgroundColor: '#121024',
    borderRadius: 18,
    borderWidth: 1,
    borderColor: 'rgba(255, 255, 255, 0.1)',
    overflow: 'hidden',
  },
  settingsBody: {
    padding: 16,
    gap: 14,
  },
  settingsHint: {
    color: '#94a3b8',
    fontSize: 12,
    lineHeight: 18,
  },
  settingsInput: {
    backgroundColor: 'rgba(14, 12, 30, 0.95)',
    borderWidth: 1.5,
    borderColor: 'rgba(139, 92, 246, 0.4)',
    borderRadius: 12,
    paddingHorizontal: 12,
    height: 46,
    color: '#ffffff',
    fontSize: 14,
  },
  connBadge: {
    flexDirection: 'row',
    alignItems: 'center',
    gap: 8,
    padding: 10,
    borderRadius: 10,
    borderWidth: 1,
  },
  connBadgeOk: {
    backgroundColor: 'rgba(16, 185, 129, 0.12)',
    borderColor: 'rgba(16, 185, 129, 0.35)',
  },
  connBadgeErr: {
    backgroundColor: 'rgba(239, 68, 68, 0.12)',
    borderColor: 'rgba(239, 68, 68, 0.35)',
  },
  connText: {
    flex: 1,
    fontSize: 12,
    fontWeight: '600',
  },
  settingsActions: {
    flexDirection: 'row',
    gap: 10,
  },
  settingsSecondaryBtn: {
    flex: 1,
    alignItems: 'center',
    justifyContent: 'center',
    paddingVertical: 11,
    borderRadius: 10,
    backgroundColor: 'rgba(255, 255, 255, 0.08)',
  },
  settingsSecondaryText: {
    color: '#e2e8f0',
    fontSize: 13,
    fontWeight: '700',
  },
  settingsSaveBtn: {
    flex: 1.4,
    alignItems: 'center',
    justifyContent: 'center',
    paddingVertical: 11,
    borderRadius: 10,
    backgroundColor: '#8b5cf6',
  },
  settingsSaveText: {
    color: '#ffffff',
    fontSize: 13,
    fontWeight: '700',
  },
  loadingBanner: {
    flexDirection: 'row',
    alignItems: 'center',
    justifyContent: 'center',
    padding: 12,
    gap: 10,
  },
  loadingBannerText: {
    color: '#c4b5fd',
    fontSize: 13,
    fontWeight: '500',
  },
  postSection: {
    marginTop: 20,
  },
  postCard: {
    backgroundColor: 'rgba(20, 16, 42, 0.85)',
    borderRadius: 20,
    padding: 16,
    borderWidth: 1,
    borderColor: 'rgba(255, 255, 255, 0.08)',
    gap: 16,
  },
  postHeader: {
    flexDirection: 'row',
    alignItems: 'center',
  },
  postMeta: {
    flex: 1,
  },
  postTitle: {
    color: '#ffffff',
    fontSize: 16,
    fontWeight: '700',
  },
  postAuthor: {
    color: '#94a3b8',
    fontSize: 12,
    marginTop: 2,
  },
  toolbar: {
    flexDirection: 'row',
    alignItems: 'center',
    justifyContent: 'space-between',
    backgroundColor: 'rgba(14, 12, 30, 0.8)',
    padding: 10,
    borderRadius: 10,
  },
  selectToggle: {
    flexDirection: 'row',
    alignItems: 'center',
    gap: 8,
  },
  selectToggleText: {
    color: '#e2e8f0',
    fontSize: 13,
    fontWeight: '600',
  },
  batchBtn: {
    flexDirection: 'row',
    alignItems: 'center',
    backgroundColor: '#7c3aed',
    paddingVertical: 8,
    paddingHorizontal: 12,
    borderRadius: 8,
    gap: 6,
  },
  batchBtnDisabled: {
    opacity: 0.4,
  },
  batchBtnText: {
    color: '#ffffff',
    fontSize: 12,
    fontWeight: '700',
    flexShrink: 1,
  },
  actionsRow: {
    flexDirection: 'row',
    gap: 10,
  },
  actionBtn: {
    flex: 1,
    justifyContent: 'center',
    paddingVertical: 10,
    borderRadius: 10,
  },
  zipBtn: {
    flexDirection: 'row',
    alignItems: 'center',
    justifyContent: 'center',
    backgroundColor: '#0e7490',
    paddingVertical: 10,
    borderRadius: 10,
    gap: 8,
  },
  grid: {
    flexDirection: 'row',
    flexWrap: 'wrap',
    rowGap: 12,
    justifyContent: 'space-between',
  },
  card: {
    width: '48%',
    backgroundColor: '#121024',
    borderRadius: 14,
    borderWidth: 1.5,
    borderColor: 'rgba(255, 255, 255, 0.08)',
    overflow: 'hidden',
    position: 'relative',
  },
  cardSelected: {
    borderColor: '#8b5cf6',
  },
  cardCheck: {
    position: 'absolute',
    top: 8,
    left: 8,
    zIndex: 10,
    backgroundColor: 'rgba(14, 12, 30, 0.85)',
    borderRadius: 6,
    padding: 3,
  },
  thumbContainer: {
    width: '100%',
    aspectRatio: 1,
    backgroundColor: '#04030a',
    position: 'relative',
  },
  thumbImage: {
    width: '100%',
    height: '100%',
  },
  playBadge: {
    position: 'absolute',
    inset: 0,
    alignItems: 'center',
    justifyContent: 'center',
    backgroundColor: 'rgba(0, 0, 0, 0.35)',
  },
  typeBadge: {
    position: 'absolute',
    top: 8,
    right: 8,
    paddingVertical: 3,
    paddingHorizontal: 6,
    borderRadius: 6,
  },
  typeBadgeVideo: {
    backgroundColor: '#22d3ee',
  },
  typeBadgeImage: {
    backgroundColor: '#fbbf24',
  },
  typeBadgeText: {
    color: '#0b0b12',
    fontSize: 10,
    fontWeight: '800',
  },
  cardFooter: {
    padding: 10,
    gap: 8,
  },
  cardDetails: {
    flexDirection: 'row',
    alignItems: 'center',
    justifyContent: 'space-between',
  },
  resPill: {
    fontSize: 10,
    color: '#c4b5fd',
    backgroundColor: 'rgba(139, 92, 246, 0.15)',
    paddingHorizontal: 6,
    paddingVertical: 2,
    borderRadius: 4,
    fontWeight: '600',
  },
  sizePill: {
    fontSize: 10,
    color: '#94a3b8',
    fontWeight: '600',
  },
  downloadBtn: {
    flexDirection: 'row',
    alignItems: 'center',
    justifyContent: 'center',
    backgroundColor: 'rgba(255, 255, 255, 0.08)',
    paddingVertical: 6,
    borderRadius: 8,
    gap: 6,
  },
  downloadBtnText: {
    color: '#ffffff',
    fontSize: 12,
    fontWeight: '600',
  },
  modalBackdrop: {
    flex: 1,
    backgroundColor: 'rgba(0,0,0,0.92)',
    alignItems: 'center',
    justifyContent: 'center',
    padding: 16,
  },
  modalContent: {
    width: '100%',
    maxHeight: '85%',
    backgroundColor: '#121024',
    borderRadius: 16,
    overflow: 'hidden',
  },
  modalHeader: {
    flexDirection: 'row',
    alignItems: 'center',
    justifyContent: 'space-between',
    padding: 14,
    borderBottomWidth: 1,
    borderBottomColor: 'rgba(255,255,255,0.08)',
  },
  modalTitle: {
    color: '#ffffff',
    fontSize: 14,
    fontWeight: '700',
  },
  modalImage: {
    width: '100%',
    height: 400,
  },
  modalNote: {
    color: '#94a3b8',
    fontSize: 12,
    paddingHorizontal: 14,
    paddingVertical: 10,
  },
  savedViewerBackdrop: {
    flex: 1,
    backgroundColor: '#000000',
  },
  savedViewerHeader: {
    flexDirection: 'row',
    alignItems: 'center',
    justifyContent: 'space-between',
    gap: 12,
    paddingHorizontal: 16,
    paddingVertical: 12,
  },
  savedViewerTitle: {
    flex: 1,
    color: '#ffffff',
    fontSize: 14,
    fontWeight: '700',
  },
  savedViewerBody: {
    flex: 1,
  },
  savedViewerImage: {
    flex: 1,
    width: '100%',
  },
  savedViewerVideo: {
    flex: 1,
    width: '100%',
  },
  savedContainer: {
    flex: 1,
    backgroundColor: '#0b0b12',
  },
  savedHeader: {
    flexDirection: 'row',
    alignItems: 'center',
    paddingHorizontal: 16,
    paddingTop: 6,
    paddingBottom: 12,
  },
  savedIconBtn: {
    width: 40,
    height: 40,
    borderRadius: 20,
    alignItems: 'center',
    justifyContent: 'center',
    backgroundColor: 'rgba(139, 92, 246, 0.15)',
  },
  savedSpacer: {
    width: 40,
  },
  savedTitleWrap: {
    flex: 1,
    alignItems: 'center',
  },
  savedTitle: {
    fontSize: 22,
    fontWeight: '800',
    color: '#ffffff',
  },
  savedFolder: {
    fontSize: 11,
    color: '#94a3b8',
    marginTop: 2,
  },
  savedTabs: {
    flexDirection: 'row',
    marginHorizontal: 16,
    marginBottom: 12,
    padding: 4,
    borderRadius: 12,
    backgroundColor: 'rgba(20, 16, 42, 0.85)',
    borderWidth: 1,
    borderColor: 'rgba(255, 255, 255, 0.08)',
  },
  savedTab: {
    flex: 1,
    alignItems: 'center',
    paddingVertical: 9,
    borderRadius: 9,
  },
  savedTabActive: {
    backgroundColor: '#7c3aed',
  },
  savedTabText: {
    fontSize: 14,
    fontWeight: '700',
    color: '#94a3b8',
  },
  savedTabTextActive: {
    color: '#ffffff',
  },
  savedList: {
    paddingHorizontal: 16,
    paddingBottom: 30,
    flexGrow: 1,
  },
  savedRow: {
    flexDirection: 'row',
    alignItems: 'center',
    gap: 14,
    padding: 10,
    marginBottom: 10,
    borderRadius: 14,
    backgroundColor: 'rgba(20, 16, 42, 0.85)',
    borderWidth: 1,
    borderColor: 'rgba(255, 255, 255, 0.07)',
  },
  savedThumbWrap: {
    width: 68,
    height: 68,
    borderRadius: 10,
    overflow: 'hidden',
    backgroundColor: '#12101f',
  },
  savedThumb: {
    width: '100%',
    height: '100%',
  },
  savedThumbPlaceholder: {
    flex: 1,
    alignItems: 'center',
    justifyContent: 'center',
  },
  savedPlayBadge: {
    position: 'absolute',
    right: 5,
    bottom: 5,
    width: 20,
    height: 20,
    borderRadius: 10,
    alignItems: 'center',
    justifyContent: 'center',
    backgroundColor: 'rgba(0, 0, 0, 0.7)',
  },
  savedMeta: {
    flex: 1,
    gap: 4,
  },
  savedName: {
    color: '#e2e8f0',
    fontSize: 13,
    fontWeight: '600',
    lineHeight: 18,
  },
  savedSub: {
    color: '#94a3b8',
    fontSize: 11,
  },
  savedEmpty: {
    flex: 1,
    alignItems: 'center',
    justifyContent: 'center',
    gap: 8,
    paddingVertical: 70,
  },
  savedEmptyTitle: {
    color: '#cbd5e1',
    fontSize: 16,
    fontWeight: '700',
  },
  savedEmptyText: {
    color: '#64748b',
    fontSize: 12,
    textAlign: 'center',
    paddingHorizontal: 28,
    lineHeight: 18,
  },
});
