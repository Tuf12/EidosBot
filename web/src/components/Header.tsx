import React, { useState } from 'react';
import { AgentState, BackgroundActivity, JobFocusState } from '../types/gateway';
import { NotificationPermissionState } from '../hooks/useBackgroundKeepAlive';
import {
  Bot,
  Key,
  Eye,
  EyeOff,
  RefreshCw,
  Plus,
  History,
  Bell,
  BellRing,
  BellOff,
  Settings,
  Briefcase,
} from 'lucide-react';

interface HeaderProps {
  connected: boolean;
  state: AgentState;
  stateDetails: string;
  isKilled: boolean;
  backgroundWork?: BackgroundActivity;
  jobFocus?: JobFocusState | null;
  token: string;
  conversationTitle?: string;
  isSyncing?: boolean;
  notificationPermission?: NotificationPermissionState;
  onOpenBackgroundSettings?: () => void;
  onRefreshSync?: () => void;
  onNewChat?: () => void;
  onOpenConversations?: () => void;
  onOpenModelSettings?: () => void;
  onSetToken: (token: string) => void;
  onKill?: () => void;
  onReset?: () => void;
}

export const Header: React.FC<HeaderProps> = ({
  connected,
  state,
  stateDetails,
  isKilled,
  backgroundWork,
  jobFocus,
  token,
  conversationTitle = 'New Chat',
  isSyncing = false,
  notificationPermission = 'default',
  onOpenBackgroundSettings,
  onRefreshSync,
  onNewChat,
  onOpenConversations,
  onOpenModelSettings,
  onSetToken,
  onKill,
  onReset,
}) => {
  const [showTokenDialog, setShowTokenDialog] = useState(false);
  const [tempToken, setTempToken] = useState(token);
  const [showPassword, setShowPassword] = useState(false);

  const getStatusColor = () => {
    if (!connected) return 'bg-gray-500';
    if (isKilled) return 'bg-[#ff5555] shadow-[0_0_10px_#ff5555]';
    if (['thinking', 'executing', 'perceiving'].includes(state.toLowerCase())) {
      return 'bg-[#f1fa8c] shadow-[0_0_10px_#f1fa8c] animate-pulse';
    }
    return 'bg-[#50fa7b] shadow-[0_0_10px_#50fa7b]';
  };

  const getStatusLabel = () => {
    if (!connected) return 'Offline';
    if (isKilled) return 'STOPPED';
    return state.toUpperCase();
  };

  const handleSaveToken = () => {
    onSetToken(tempToken.trim());
    setShowTokenDialog(false);
  };

  const handlePurgeCache = async () => {
    if ((window as any).__clearPwaCacheAndReload) {
      await (window as any).__clearPwaCacheAndReload();
    } else {
      if ('caches' in window) {
        const keys = await caches.keys();
        await Promise.all(keys.map((k) => caches.delete(k)));
      }
      window.location.reload();
    }
  };

  return (
    <>
      <header className="sticky top-0 z-30 bg-[#1e1f29]/95 backdrop-blur-md border-b border-[#44475a] px-3 sm:px-4 py-2.5 flex items-center justify-between gap-2">
        {/* Left: Brand, Title, and Active Conversation Pill */}
        <div className="flex items-center gap-2 min-w-0">
          <div className="w-8 h-8 rounded-lg bg-[#bd93f9]/20 border border-[#bd93f9]/40 flex items-center justify-center text-[#bd93f9] shrink-0">
            <Bot className="w-4 h-4" />
          </div>
          <div className="min-w-0">
            <div className="flex items-center gap-1.5 flex-wrap">
              <h1 className="text-sm sm:text-base font-bold text-[#f8f8f2] tracking-tight">EidosBot</h1>
              {isKilled && onReset ? (
                <button
                  type="button"
                  onClick={onReset}
                  title="Emergency Stop active. Click to reset."
                  className="flex items-center gap-1 bg-[#ff5555]/20 hover:bg-[#ff5555]/30 border border-[#ff5555] px-1.5 py-0.5 rounded-full text-[10px] sm:text-[11px] font-semibold shrink-0 transition active:scale-95 cursor-pointer"
                >
                  <span className={`w-1.5 h-1.5 rounded-full ${getStatusColor()}`} />
                  <span className="text-[#f8f8f2]">{getStatusLabel()} 🔄</span>
                </button>
              ) : (
                <div className="flex items-center gap-1 bg-[#282a36] border border-[#44475a] px-1.5 py-0.5 rounded-full text-[10px] sm:text-[11px] font-semibold shrink-0">
                  <span className={`w-1.5 h-1.5 rounded-full ${getStatusColor()}`} />
                  <span className="text-[#f8f8f2]">{getStatusLabel()}</span>
                </div>
              )}
              {backgroundWork?.active && (
                <div
                  className="flex items-center gap-1 bg-[#bd93f9]/20 border border-[#bd93f9]/50 text-[#bd93f9] px-2 py-0.5 rounded-full text-[10px] sm:text-[11px] font-semibold shrink-0 animate-pulse"
                  title={
                    backgroundWork.details
                      ? `${backgroundWork.task}: ${backgroundWork.details}`
                      : `Working in background: ${backgroundWork.task || 'Active'}`
                  }
                >
                  <span className="w-1.5 h-1.5 rounded-full bg-[#bd93f9] animate-ping" />
                  <span>⚡ {backgroundWork.task || 'Background Task'}</span>
                </div>
              )}
              {/* Primary Job Scope Tag (PROJECT_JOBS.md Phase 13.6 & Phase 14) */}
              {jobFocus?.primary && (
                <div
                  className="flex items-center gap-1 bg-[#8be9fd]/15 border border-[#8be9fd]/40 text-[#8be9fd] px-2 py-0.5 rounded-full text-[10px] sm:text-[11px] font-semibold shrink-0"
                  title={[
                    `Primary Job: ${jobFocus.primary.name}`,
                    jobFocus.primary.parent_name
                      ? `Parent Job: ${jobFocus.primary.parent_name} (${jobFocus.primary.parent_job_id || ''})`
                      : null,
                    `ID: ${jobFocus.primary.job_id}`,
                    jobFocus.primary.path ? `Path: ${jobFocus.primary.path}` : null,
                  ]
                    .filter(Boolean)
                    .join('\n')}
                >
                  <Briefcase className="w-3 h-3 text-[#8be9fd]" />
                  <span className="truncate max-w-[160px] sm:max-w-[240px]">
                    Job · {jobFocus.primary.parent_name ? `${jobFocus.primary.parent_name} › ${jobFocus.primary.name}` : jobFocus.primary.name}
                    {jobFocus.integrations && jobFocus.integrations.length > 0 ? ` · ${jobFocus.integrations[0].name}` : ''}
                  </span>
                </div>
              )}
              {/* Standalone Integration Focus Tag (PROJECT_JOBS.md Phase 14) */}
              {!jobFocus?.primary && jobFocus?.integration_focus && (
                <div
                  className="flex items-center gap-1 bg-[#ffb86c]/15 border border-[#ffb86c]/40 text-[#ffb86c] px-2 py-0.5 rounded-full text-[10px] sm:text-[11px] font-semibold shrink-0"
                  title={`Integration Focus: ${jobFocus.integration_focus}`}
                >
                  <span className="w-1.5 h-1.5 rounded-full bg-[#ffb86c]" />
                  <span className="truncate max-w-[130px] sm:max-w-[180px]">
                    Integration · {jobFocus.integration_focus}
                  </span>
                </div>
              )}
              {/* Running Attached Job Chips */}
              {jobFocus?.running?.map((r) => (
                <div
                  key={r.job_id}
                  className="flex items-center gap-1 bg-[#50fa7b]/15 border border-[#50fa7b]/40 text-[#50fa7b] px-1.5 py-0.5 rounded-full text-[9px] sm:text-[10px] font-medium shrink-0 animate-pulse"
                  title={`Running worker: ${r.name}`}
                >
                  <span className="w-1.5 h-1.5 rounded-full bg-[#50fa7b]" />
                  <span className="truncate max-w-[110px]">
                    Running · {r.name} {r.completed_items !== undefined && r.total_items ? `${r.completed_items}/${r.total_items}` : ''}
                  </span>
                </div>
              ))}
            </div>

            {/* Conversation Topic / Status Details */}
            <div className="flex items-center gap-1.5 text-[11px] truncate">
              {onOpenConversations ? (
                <button
                  onClick={onOpenConversations}
                  title="Click to view/switch past conversation threads"
                  className="text-[#bd93f9] font-medium hover:underline truncate max-w-[140px] sm:max-w-[200px]"
                >
                  {conversationTitle}
                </button>
              ) : (
                <span className="text-[#bd93f9] font-medium truncate max-w-[140px] sm:max-w-[200px]">
                  {conversationTitle}
                </span>
              )}
              {backgroundWork?.active && backgroundWork.details && (
                <span className="text-[#bd93f9] truncate hidden sm:inline">• ⚡ {backgroundWork.details}</span>
              )}
              {stateDetails && (
                <span className="text-[#6272a4] truncate hidden sm:inline">• {stateDetails}</span>
              )}
            </div>
          </div>
        </div>

        {/* Right: Actions (New Chat, Sync/Refresh, Past Chats, Auth, Kill) */}
        <div className="flex items-center gap-1.5 shrink-0">
          {/* New Chat Button */}
          {onNewChat && (
            <button
              onClick={onNewChat}
              title="Start a new conversation thread (syncs with desktop)"
              className="flex items-center gap-1 px-2.5 py-1.5 rounded-lg bg-[#50fa7b] text-[#1e1f29] font-bold text-xs hover:bg-[#50fa7b]/90 transition active:scale-95 shadow-sm"
            >
              <Plus className="w-3.5 h-3.5 stroke-[3]" />
              <span className="hidden xs:inline sm:inline">New</span>
            </button>
          )}

          {/* Sync / Refresh with Desktop Button */}
          {onRefreshSync && (
            <button
              onClick={onRefreshSync}
              disabled={isSyncing}
              title="Refresh / Sync chat and state with desktop app"
              className={`p-1.5 sm:px-2.5 sm:py-1.5 rounded-lg border transition active:scale-95 flex items-center gap-1 text-xs font-semibold ${
                isSyncing
                  ? 'bg-[#bd93f9]/20 border-[#bd93f9] text-[#bd93f9]'
                  : 'bg-[#282a36] border-[#44475a] text-[#f8f8f2] hover:border-[#bd93f9] hover:text-[#bd93f9]'
              }`}
            >
              <RefreshCw className={`w-3.5 h-3.5 ${isSyncing ? 'animate-spin' : ''}`} />
              <span className="hidden sm:inline">Sync</span>
            </button>
          )}

          {/* Past Chats Button */}
          {onOpenConversations && (
            <button
              onClick={onOpenConversations}
              title="Browse and resume past conversations"
              className="p-1.5 sm:p-2 rounded-lg bg-[#282a36] border border-[#44475a] text-[#8be9fd] hover:border-[#8be9fd] transition active:scale-95"
            >
              <History className="w-3.5 h-3.5 sm:w-4 sm:h-4" />
            </button>
          )}

          {/* Key / Auth Button */}
          <button
            onClick={() => {
              setTempToken(token);
              setShowTokenDialog(true);
            }}
            title="Configure Auth Token"
            className="p-1.5 sm:p-2 rounded-lg bg-[#282a36] border border-[#44475a] text-[#bd93f9] hover:bg-[#44475a] transition active:scale-95"
          >
            <Key className="w-3.5 h-3.5 sm:w-4 sm:h-4" />
          </button>

          {/* Background & Notifications Button */}
          {onOpenBackgroundSettings && (
            <button
              onClick={onOpenBackgroundSettings}
              title={
                notificationPermission === 'granted'
                  ? 'Background notifications active (Click for settings)'
                  : notificationPermission === 'denied'
                  ? 'Notifications blocked (Click for settings)'
                  : 'Enable background notifications & Android settings'
              }
              className={`p-1.5 sm:p-2 rounded-lg border transition active:scale-95 relative ${
                notificationPermission === 'granted'
                  ? 'bg-[#282a36] border-[#50fa7b]/50 text-[#50fa7b]'
                  : notificationPermission === 'denied'
                  ? 'bg-[#282a36] border-[#ff5555]/50 text-[#ff5555]'
                  : 'bg-[#282a36] border-[#ffb86c]/50 text-[#ffb86c]'
              }`}
            >
              {notificationPermission === 'granted' ? (
                <BellRing className="w-3.5 h-3.5 sm:w-4 sm:h-4" />
              ) : notificationPermission === 'denied' ? (
                <BellOff className="w-3.5 h-3.5 sm:w-4 sm:h-4" />
              ) : (
                <>
                  <Bell className="w-3.5 h-3.5 sm:w-4 sm:h-4" />
                  <span className="absolute -top-0.5 -right-0.5 w-2 h-2 rounded-full bg-[#ffb86c] animate-pulse" />
                </>
              )}
            </button>
          )}

          {/* Settings Button (Change AI Models) */}
          {onOpenModelSettings && (
            <button
              onClick={onOpenModelSettings}
              title="Settings (Change AI models & providers)"
              aria-label="Settings"
              className="p-1.5 sm:p-2 rounded-lg bg-[#282a36] border border-[#44475a] text-[#8be9fd] hover:border-[#8be9fd] hover:text-[#8be9fd] transition active:scale-95"
            >
              <Settings className="w-3.5 h-3.5 sm:w-4 sm:h-4" />
            </button>
          )}
        </div>
      </header>

      {/* Auth Token Dialog */}
      {showTokenDialog && (
        <div className="fixed inset-0 z-50 bg-black/70 backdrop-blur-sm flex items-center justify-center p-4">
          <div className="bg-[#282a36] border border-[#44475a] rounded-xl p-5 w-full max-w-sm shadow-2xl">
            <h2 className="text-base font-bold text-[#bd93f9] mb-2 flex items-center gap-2">
              <Key className="w-4 h-4" /> Gateway Auth Token
            </h2>
            <p className="text-xs text-[#6272a4] mb-3">
              Enter the bearer token configured in your EidosBot <code className="bg-[#1e1f29] px-1 py-0.5 rounded text-[#f8f8f2]">config.yaml</code>.
            </p>
            <div className="relative mb-4">
              <input
                type={showPassword ? 'text' : 'password'}
                value={tempToken}
                onChange={(e) => setTempToken(e.target.value)}
                placeholder="eidos-secret-token"
                className="w-full bg-[#1e1f29] border border-[#44475a] rounded-lg pl-3 pr-10 py-2 text-sm text-[#f8f8f2] focus:outline-none focus:border-[#bd93f9]"
              />
              <button
                type="button"
                onClick={() => setShowPassword(!showPassword)}
                className="absolute right-2.5 top-1/2 -translate-y-1/2 text-[#6272a4] hover:text-[#f8f8f2]"
                tabIndex={-1}
              >
                {showPassword ? <EyeOff className="w-4 h-4" /> : <Eye className="w-4 h-4" />}
              </button>
            </div>
            <div className="pt-3 border-t border-[#44475a]/50 flex items-center justify-between">
              <button
                type="button"
                onClick={handlePurgeCache}
                title="Force refresh app and clear PWA cache"
                className="flex items-center gap-1.5 text-[11px] text-[#ffb86c] hover:underline"
              >
                <RefreshCw className="w-3.5 h-3.5" /> Force Update App
              </button>
              <div className="flex gap-2">
                <button
                  onClick={() => setShowTokenDialog(false)}
                  className="px-3 py-1.5 rounded-lg border border-[#44475a] text-xs font-semibold text-[#f8f8f2] hover:bg-[#44475a]"
                >
                  Cancel
                </button>
                <button
                  onClick={handleSaveToken}
                  className="px-4 py-1.5 rounded-lg bg-[#bd93f9] text-[#1e1f29] text-xs font-bold hover:bg-[#bd93f9]/90"
                >
                  Save
                </button>
              </div>
            </div>
          </div>
        </div>
      )}
    </>
  );
};
