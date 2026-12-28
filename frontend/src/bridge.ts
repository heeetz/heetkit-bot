import { catalogFor } from './i18n/core'
import { common } from './i18n/common'
import { shell } from './i18n/app'
export interface AppStatus {
  running: boolean
  twitch_connected: boolean
  twitch_connection_state: TwitchConnectionState
  raid_subscription_degraded?: boolean
  twitch_recovery?: { reason: string; cause?: string; attempt: number; elapsed_seconds: number; next_retry_seconds: number | null } | null
  uptime_seconds: number
  channel: string
  /** Channel user ID (or "unassigned") whose commands, reactions, announcements and filters are loaded. */
  command_set?: string
  leaderboard_channel_id?: string | null
  account: string
  operation?: BrowserOperation
}

export type BrowserOperationMode = 'always_on' | 'stream_only' | 'manual' | 'disabled'
export type BrowserStreamStatus = 'live' | 'offline' | 'unknown'

export interface LeaderboardPeriod {
  period: string
  started_at: string
  ends_at: string | null
  partial: boolean
  rows: { place: number; nickname: string; messages: number }[]
}

export interface LeaderboardSnapshot {
  channel_id: string
  connected: boolean
  stream_status: BrowserStreamStatus
  counting_enabled?: boolean
  exclusions: string[]
  month: LeaderboardPeriod
  stream?: LeaderboardPeriod
}

export interface BrowserOperation {
  mode: BrowserOperationMode
  desired_running: boolean
  pending: boolean
  stream_status: BrowserStreamStatus
  last_known_stream_status: 'live' | 'offline' | null
  last_checked_at: string | null
  error: null | 'connection_failed'
  paused?: boolean
}

export type TwitchConnectionState =
  | 'stopped'
  | 'connecting'
  | 'connected'
  | 'reconnecting'
  | 'auth_required'
  | 'failed'

export function twitchConnectionLabel(state: TwitchConnectionState): string {
  return catalogFor(common).connection[state] ?? state
}

export function twitchAuthorizationLabel(state: TwitchConnectionState, tokenCacheAvailable: boolean): string {
  const text = catalogFor(common).authorization
  if (state === 'connected') return text.verified
  if (state === 'auth_required') return text.required
  return tokenCacheAvailable ? text.notVerifiedCache : text.notVerified
}

export interface RaidShoutout {
  enabled: boolean
  min_viewers: number
  message: string
  repeat: number
}

export interface CommandInfo {
  name: string
  primary_name?: string
  aliases: string[]
  display_name?: string
  removed?: boolean
  entry_limit?: number
  chat_template?: string
  raid?: RaidShoutout
  minimum_permission?: string
  identity_editable?: boolean
  supports_send_as?: boolean
  send_as?: SendAs | null
  default_send_as?: SendAs
  help_text?: string
  description?: string
  enabled: boolean
  available: boolean
  unavailable_reason: string | null
  permission: string
  stream_availability?: StreamAvailability
  cooldown: {
    per_user_seconds: number
    global_seconds: number
  }
  hidden: boolean
  default_settings: CommandSettings
  saved: boolean
  has_saved_override: boolean
}

export interface CommandSettings {
  primary_name?: string
  enabled: boolean
  removed?: boolean
  aliases?: string[]
  display_name?: string
  entry_limit?: number
  chat_template?: string
  permission: string
  stream_availability?: StreamAvailability
  cooldown: {
    per_user_seconds: number
    global_seconds: number
  }
}

export interface CommandSettingsMetadata {
  primary_name?: string
  aliases?: string[]
  display_name?: string
  entry_limit?: number
  chat_template?: string
  raid?: RaidShoutout
  stream_availability?: StreamAvailability
  send_as?: SendAs
  reactivate_removed?: boolean
}

export interface AutoReplySettings {
  mentions: boolean
  replies: boolean
  keywords_enabled: boolean
  random_enabled: boolean
  random_mode: 'skip' | 'answer'
  web_search: boolean
  keywords: string[]
  chance_percent: number
  context_messages: number
  channel_cooldown_seconds: number
  max_replies: number
  period_seconds: number
  viewer_cooldown_seconds: number
  ignored_logins: string[]
}

export interface AutoReplyResponse extends ActionResult {
  settings: AutoReplySettings
  command_set: string
  name: string
}

export type PriorityRoleName = 'moderator' | 'vip' | 'subscriber'
export interface CommandSet {
  key: string
  /** Saved or connected channel name; empty for an unknown channel. */
  name: string
  saved: boolean
}

export interface CommandSetsResponse extends ActionResult {
  active?: string
  connected?: string
  sets?: CommandSet[]
}

export type CooldownPriority = Record<PriorityRoleName, { enabled: boolean; cooldown_seconds: number }>

export interface CommandsResponse {
  command_set: string
  command_prefix: string
  permissions: string[]
  commands: CommandInfo[]
}

export type SendAs = 'chat' | 'mention' | 'reply'

export type CustomResponseMode = 'single' | 'random' | 'burst' | 'script'

export interface CustomCommandInput {
  id?: string | null
  name: string
  enabled: boolean
  responses: string[]
  permission: string
  per_user_seconds: number
  global_seconds: number
  aliases: string[]
  stream_availability?: StreamAvailability
  response_mode?: CustomResponseMode
  send_as?: SendAs
  burst_max_count?: number
  burst_count?: number
  burst_allow_override?: boolean
  burst_interval_ms?: number
  count?: number
}

export interface CustomCommandInfo extends CustomCommandInput {
  id: string
  response_mode: CustomResponseMode
  creation_order?: number
}

export type StreamAvailability = 'anytime' | 'live_only' | 'offline_only'

export interface ChatReaction {
  id: string
  enabled: boolean
  match_mode: 'exact' | 'contains'
  text: string
  case_sensitive: boolean
  probability: number
  cooldown_seconds: number
  responses: string[]
  creation_order?: number
}

export interface ChatReactionsResponse extends ActionResult {
  command_set: string
  triggers: ChatReaction[]
  revision: string
}

export interface AnnouncementInput {
  id?: string | null
  name: string
  enabled: boolean
  messages: string[]
  message_mode: 'single' | 'random'
  delivery_mode?: 'regular' | 'highlighted'
  interval_seconds: number
  min_messages: number
  stream_availability: StreamAvailability
}

export interface AnnouncementInfo extends AnnouncementInput {
  id: string
  status: {
    next_run_at: string | null
    last_sent_at: string | null
    last_outcome: string | null
    eligible_messages: number
  }
}

export interface AnnouncementsResponse {
  command_set: string
  ok: boolean
  announcements: AnnouncementInfo[]
  revision?: string
  error?: string
}

export interface CustomCommandsResponse {
  command_set: string
  command_prefix: string
  permissions: string[]
  variables: string[]
  commands: CustomCommandInfo[]
}

export interface CommandRestriction {
  id: string
  channel_id: string | null
  twitch_user_id: string | null
  scope?: 'channel' | 'global_ai'
  identity_state?: 'verified' | 'unresolved'
  username: string
  command_ids: string[]
  expires_at: string | null
  note: string
}

export interface OptOutUser {
  twitch_user_id: string
  username: string | null
  opted_out_at: string | null
}

export interface OptOutsResponse extends ActionResult {
  users: OptOutUser[]
  total: number
  offset: number
  limit: number
}

export interface CommandRestrictionChoice {
  id: string
  label: string
}

export interface CommandRestrictionsResponse extends ActionResult {
  command_set: string
  channel_id: string | null
  commands: CommandRestrictionChoice[]
  restrictions: CommandRestriction[]
}

export interface CommandRestrictionInput {
  scope?: 'channel' | 'global_ai'
  id?: string
  username: string
  command_ids: string[]
  expires_at: string | null
  note: string
}

export type FilterCategoryName = 'words' | 'phrases' | 'patterns'

export interface FilterEntry {
  value: string
  origin: 'default' | 'local'
  valid: boolean
  error?: string | null
}

export interface FilterCategory {
  rules: FilterEntry[]
  defaults: string[]
  load_error?: string | null
}

export interface FiltersResponse {
  command_set: string
  words: FilterCategory
  phrases: FilterCategory
  patterns: FilterCategory
}

export interface FilterInput {
  words: string[]
  phrases: string[]
  patterns: string[]
}

export interface FilterActionResult extends ActionResult {
  invalid_rule?: { category: FilterCategoryName; index: number }
}

export type FilterTestResult =
  | (FilterActionResult & {
    ok: true
    source: 'active' | 'draft'
    decision: 'ALLOW' | 'BLOCK'
    category: FilterCategoryName | null
    rule: string | null
    timed_out: boolean
  })
  | (FilterActionResult & {
    ok: false
    error: string
  })

export interface AIStatus {
  command_set: string
  provider?: string
  enabled: boolean
  available: boolean
  memory_enabled: boolean
  active_personality: string
  available_personalities: string[]
  model: string
}

export interface BlockedAIUser {
  username: string
  has_user_id: boolean
}

export interface AIUserBlocksResponse extends ActionResult {
  users?: BlockedAIUser[]
}

export interface PersonalityInfo {
  name: string
  prompt: string
  built_in_prompt: string
  is_builtin: boolean
  prompt_saved: boolean
  has_saved_override: boolean
}

export interface PersonalitiesResponse {
  active_personality: string
  active_personality_saved: boolean
  personalities: PersonalityInfo[]
  profile_instructions: string
  profile_instructions_saved: boolean
  protected_shared_instructions: string
}

export interface AppSettings {
  auto_start_bot: boolean
  start_minimized: boolean
  minimize_to_tray: boolean
  close_to_tray: boolean
  tray_available: boolean
}

export interface AppSettingsResponse extends ActionResult {
  settings?: AppSettings
}

export interface ProfileInfo {
  path: string
}

export interface ConfigurationExportResponse extends ActionResult {
  filename?: string
  archive_base64?: string
  saved?: boolean
  cancelled?: boolean
}

/** What a configuration file can carry; the first seven belong to a channel. */
export const TRANSFER_SECTIONS = ['commands', 'triggers', 'announcements', 'filters', 'restrictions', 'limits', 'auto_replies', 'personalities', 'ai'] as const
export type TransferSection = typeof TRANSFER_SECTIONS[number]

export interface ConfigurationImportSection {
  name: string
  channel?: boolean
  incoming_count: number
  current_count: number
  /** Plain strings are data (names); facts carry a code the panel translates. */
  details?: (string | { code: string; params: Record<string, string | number> })[]
}

export interface ConfigurationImportPreviewResponse extends ActionResult {
  preview_token?: string
  application_version?: string
  format_version?: number
  /** The loaded channel settings that channel sections are imported into. */
  channel?: string
  sections?: ConfigurationImportSection[]
  effects?: string[]
  preserved?: string[]
}

export interface ConfigurationImportResponse extends ActionResult {
  effects?: string[]
}

export interface TwitchConnectionSettings {
  target_channel: string
  target_channel_user_id: string
  active_channel: string
  active_channel_user_id: string
  presets: TwitchConnectionPreset[]
  selected_preset_id: string | null
  active_preset_id: string | null
  requires_reconnect: boolean
  bot_username: string
  bot_user_id: string
  client_id: string
  requires_restart: boolean
  requires_secret_restart?: boolean
  requires_cleanup_restart?: boolean
  active_client_id?: string
  active_bot_username?: string
  active_bot_user_id?: string
  running: boolean
  connected: boolean
  oauth_token_available: boolean
  saved_bot_authorization?: boolean
  oauth_callback_url: string
  management_url?: string
  authorization_mode?: 'paste' | 'redirect'
  authorization_attempt?: 'idle' | 'pending' | 'completed' | 'failed' | 'expired' | 'cancelled'
  authorization_expires_in?: number | null
  has_local_override: boolean
  authorization_status?: 'missing' | 'not_verified' | 'verified' | 'validation_failed'
  authorized_account?: string | null
  setup_complete?: boolean
}

export interface TwitchConnectionPreset {
  id: string
  display_name: string
  target_channel: string
  target_channel_user_id: string
}

export interface TwitchSettingsResponse extends ActionResult {
  settings?: TwitchConnectionSettings
}

export type CredentialName = 'gemini_api_key' | 'deepseek_api_key' | 'openai_api_key' | 'custom_api_key' | 'twitch_client_secret'
export type AIProviderType = 'gemini' | 'deepseek' | 'openai' | 'custom'
/** A provider connection id: the type for the first one of a type, else `<type>-<6 chars>`. */
export type AIProviderId = string
export const providerType = (id: AIProviderId) => id.split('-')[0] as AIProviderType

export interface CredentialInfo {
  name: CredentialName
  label: string
  configured: boolean
  source: 'credential_store' | 'server_file' | 'environment' | 'missing'
  managed?: boolean
  validation_status?: 'not_tested' | 'valid' | 'validation_failed'
  secure_storage_available: boolean
}

export interface CredentialsResponse extends ActionResult {
  credentials?: CredentialInfo[]
}

export interface GeminiModelPreset {
  id: string
  label: string
  description: string
}

export interface AIKeyStatus {
  configured: boolean
  source: CredentialInfo['source']
  managed: boolean
}

export interface AIProviderSettings {
  provider: string
  provider_id?: AIProviderId
  selected_model: string
  fallback_model: string
  presets: GeminiModelPreset[]
  credential: AIKeyStatus | null
  /** Any added provider can answer. */
  connected?: boolean
}

export interface AIProviderSettingsResponse extends ActionResult {
  settings?: AIProviderSettings
  providers?: { id: AIProviderType; label: string }[]
}

export interface AIModelSelection {
  provider: AIProviderId
  model: string
  thinking: string
  search: boolean
}

export interface AISetupSettings {
  primary: AIModelSelection
  fallback: AIModelSelection | null
  cross_provider_acknowledged: boolean
  max_question_length: number
  max_answer_length: number
  shared_instructions: string | null
  provider_drafts: Partial<Record<string, AIModelSelection>>
}

export interface AIConnectionInfo {
  id: AIProviderId
  type: AIProviderType
  label: string
  credential: AIKeyStatus | null
  base_url: string | null
  private_network: boolean
  models: string[]
  selected_model: string
  fallback_model: string
}

/** Add (provider set) or edit (connection_id set) one provider; an empty key keeps the saved one. */
export type AIConnectionInput = {
  connection_id?: AIProviderId
  provider?: AIProviderType
  label: string
  api_key: string
  base_url?: string
  private_network?: boolean
}

export interface AIModelCapabilities {
  known: boolean
  thinking_options: { value: string; label: string }[]
  search_supported: boolean
  search_reason: string
  attribution_required: boolean
}

export interface AISetupResponse extends ActionResult {
  settings?: AISetupSettings
  /** Added providers, grouped by type; several of one type may exist. */
  providers?: AIConnectionInfo[]
  capabilities?: Record<AIProviderType, Record<string, AIModelCapabilities>>
  /** Custom providers may opt in to private networks here (Server: only when its operator allows). */
  private_networks_allowed?: boolean
  max_providers?: number
  default_shared_instructions?: string
  retained_restrictions?: string
}

export type AILanguageMode = 'auto' | 'limited'

export interface AILanguageSettings {
  mode: AILanguageMode
  allowed_languages: string[]
  fallback_language: string
}

export interface AILanguageInfo {
  code: string
  label: string
}

export interface AILanguageSettingsResponse extends ActionResult {
  settings?: AILanguageSettings
  languages?: AILanguageInfo[]
  active_policy?: string
}

export interface AboutInfo {
  application_name: string
  application_subtitle: string
  version: string
  author: string
  author_twitch: string
  repository_url: string
  discord_contact: string
  license_name: string
  license_url: string
  third_party_notices_url: string
}

export interface ModelDiscoveryResponse extends ActionResult {
  provider_id?: AIProviderId
  models?: string[]
}

export interface UpdateCheckResponse extends ActionResult {
  current_version: string
  latest_version?: string
  update_available?: boolean
  automatic_update?: boolean
  automatic_update_reason?: string
  release_name?: string
  release_notes?: string
  published_at?: string
}

export interface DesktopUpdateProgress {
  phase?: 'downloading' | 'verifying' | 'ready'
  downloaded?: number
  total?: number
}

export interface LogEntry {
  id: number
  timestamp: string
  level: string
  source: string
  message: string
  event_kind: string | null
  context: Record<string, string | number | boolean>
  text?: string | null
  text_truncated?: boolean
}

export interface AnalyticsResponse extends ActionResult {
  days: number
  resolution: 'hour' | 'day'
  start: string
  end: string
  as_of: string
  channel_id: string | null
  connected: boolean
  retained_users: number | null
  enabled: boolean
  count_chat_messages: boolean
  available: boolean
  pending: number
  dropped: number
  write_failures: number
  metadata: Record<string, string>
  totals: Record<string, number>
  series: { day: string; metrics: Record<string, number>; coverage_seconds: number; new_users_coverage_seconds: number }[]
  commands: { name: string; label: string; metrics: Record<string, number> }[]
  providers: { name: string; metrics: Record<string, number> }[]
}

export interface LogsResponse {
  ok?: boolean
  error?: string
  entries: LogEntry[]
  next_after_id?: number
}

export interface AIPlaygroundResult {
  ok: boolean
  request_id?: string
  status?: 'pending' | 'success' | 'input_blocked' | 'output_blocked' | 'provider_unavailable' | 'api_error' | 'timeout' | 'cancelled' | 'model_unavailable' | 'configuration_error' | 'search_error' | 'search_unavailable' | 'attribution_unavailable' | 'question_too_long'
  text?: string
  moderation_source?: 'editable_filter' | 'filter_timeout' | 'protected_policy' | null
  matched_category?: string | null
  matched_rule?: string | null
  generation?: {
    provider: string
    model: string
    thinking: string
    fallback_used: boolean
    search_enabled: boolean
    search_requested: boolean
    search_used: boolean
    input_tokens?: number | null
    output_tokens?: number | null
  } | null
  error?: string
}

export interface DesktopStartupStatus {
  state: 'ready'
  windows?: boolean
}

export interface PythonApi {
  get_desktop_startup(): Promise<DesktopStartupStatus>
  get_interface_language(): Promise<ActionResult & { language?: string }>
  set_interface_language(language: string): Promise<ActionResult>
  get_app_status(): Promise<AppStatus>
  get_about_info(): Promise<AboutInfo>
  check_for_updates(): Promise<UpdateCheckResponse>
  prepare_desktop_update(version: string): Promise<ActionResult>
  get_desktop_update_progress(): Promise<DesktopUpdateProgress>
  finish_desktop_update(version: string): Promise<ActionResult>
  restart_desktop(): Promise<ActionResult>
  get_commands(): Promise<CommandsResponse>
  get_custom_commands(): Promise<CustomCommandsResponse>
  get_opt_outs(query?: string, offset?: number, limit?: number): Promise<OptOutsResponse>
  add_opt_out(username: string): Promise<OptOutsResponse>
  withdraw_opt_out(twitchUserId: string, confirmed: boolean): Promise<OptOutsResponse>
  get_command_restrictions(): Promise<CommandRestrictionsResponse>
  save_command_restriction(data: CommandRestrictionInput, expectedCommandSet: string): Promise<CommandRestrictionsResponse>
  remove_command_restriction(restrictionId: string, expectedCommandSet: string): Promise<CommandRestrictionsResponse>
  get_message_triggers(): Promise<ChatReactionsResponse>
  save_message_triggers(triggers: ChatReaction[], revision: string, expectedCommandSet: string): Promise<ChatReactionsResponse>
  get_announcements(): Promise<AnnouncementsResponse>
  save_announcements(announcements: AnnouncementInput[], revision: string | undefined, expectedCommandSet: string): Promise<ActionResult>
  get_filters(): Promise<FiltersResponse>
  get_ai_status(): Promise<AIStatus>
  get_analytics(days?: number): Promise<AnalyticsResponse>
  get_leaderboards(): Promise<{ ok: boolean; error?: string; leaderboards?: LeaderboardSnapshot | null }>
  save_leaderboard_settings(channelId: string, exclusions: string[]): Promise<{ ok: boolean; error?: string }>
  configure_analytics(enabled: boolean): Promise<ActionResult>
  configure_leaderboard_counting(enabled: boolean): Promise<ActionResult>
  reset_analytics(confirmed: boolean): Promise<ActionResult>
  get_ai_memory_limits(): Promise<ActionResult & { stored: number; context: number }>
  save_ai_memory_limits(stored: number, context: number): Promise<ActionResult & { stored: number; context: number; pruning_pending: boolean }>
  get_blocked_ai_users(): Promise<AIUserBlocksResponse>
  block_ai_user(username: string): Promise<AIUserBlocksResponse>
  unblock_ai_user(username: string): Promise<AIUserBlocksResponse>
  start_ai_playground(prompt: string): Promise<AIPlaygroundResult>
  get_ai_playground_result(requestId: string): Promise<AIPlaygroundResult>
  cancel_ai_playground(requestId: string): Promise<AIPlaygroundResult>
  get_personalities(): Promise<PersonalitiesResponse>
  get_recent_logs(after_id?: number, limit?: number, snapshot?: boolean): Promise<LogsResponse>
  get_recent_commands(): Promise<LogsResponse>
  export_activity(entryIds: number[]): Promise<ActionResult & { saved?: boolean; cancelled?: boolean }>
  apply_command_settings(commandName: string, enabled: boolean, perUserSeconds: number, globalSeconds: number, permission: string, metadata: CommandSettingsMetadata | undefined, expectedCommandSet: string): Promise<ActionResult>
  save_command_settings(commandName: string, enabled: boolean, perUserSeconds: number, globalSeconds: number, permission: string, metadata: CommandSettingsMetadata | undefined, expectedCommandSet: string): Promise<ActionResult>
  reset_command_settings(commandName: string, expectedCommandSet: string, preserveEnabled?: boolean): Promise<ActionResult>
  remove_builtin_command(commandName: string, expectedCommandSet: string): Promise<ActionResult>
  restore_builtin_command(commandName: string, expectedCommandSet: string): Promise<ActionResult>
  save_builtin_enabled(commandName: string, enabled: boolean, expectedCommandSet: string): Promise<ActionResult>
  reset_all_builtin_commands(expectedCommandSet: string, preserveEnabled?: boolean): Promise<ActionResult>
  save_custom_command(command: CustomCommandInput, expectedCommandSet: string): Promise<ActionResult>
  delete_custom_command(id: string, expectedCommandSet: string): Promise<ActionResult>
  apply_filters(payload: FilterInput, expectedCommandSet: string): Promise<FilterActionResult>
  save_filters(payload: FilterInput, expectedCommandSet: string): Promise<FilterActionResult>
  test_filters(text: string, source: 'active' | 'draft', payload?: FilterInput | null): Promise<FilterTestResult>
  set_ai_enabled(enabled: boolean, expectedCommandSet: string): Promise<ActionResult>
  set_ai_memory_enabled(enabled: boolean): Promise<ActionResult>
  apply_personality(personality: string, prompt: string): Promise<ActionResult>
  create_personality(name: string, prompt: string): Promise<ActionResult & { name?: string }>
  rename_personality(oldName: string, newName: string): Promise<ActionResult & { name?: string }>
  delete_personality(name: string): Promise<ActionResult>
  set_active_personality(name: string): Promise<ActionResult>
  save_personality(personality: string, prompt: string): Promise<ActionResult>
  reset_personality(personality: string): Promise<ActionResult>
  apply_profile_instructions(prompt: string): Promise<ActionResult>
  save_profile_instructions(prompt: string): Promise<ActionResult>
  reset_profile_instructions(): Promise<ActionResult>
  get_app_settings(): Promise<AppSettingsResponse>
  get_profile_info(): Promise<ProfileInfo>
  open_profile_folder(): Promise<ActionResult>
  export_configuration(channel: string | null, sections: TransferSection[] | null): Promise<ConfigurationExportResponse>
  preview_configuration_import(archiveBase64: string): Promise<ConfigurationImportPreviewResponse>
  apply_configuration_import(archiveBase64: string, previewToken: string, confirmed: boolean, sections: TransferSection[]): Promise<ConfigurationImportResponse>
  update_app_settings(startMinimized: boolean, minimizeToTray: boolean, closeToTray: boolean, autoStartBot: boolean): Promise<ActionResult>
  get_twitch_settings(): Promise<TwitchSettingsResponse>
  update_twitch_settings(targetChannel: string, targetChannelUserId: string, selectedPresetId?: string | null, clientId?: string, botUsername?: string, botUserId?: string): Promise<ActionResult>
  lookup_twitch_user_ids(clientId: string, logins: string[]): Promise<TwitchUserLookupResult>
  save_twitch_preset(presetId: string | null, displayName: string, targetChannel: string, targetChannelUserId: string): Promise<TwitchPresetActionResult>
  delete_twitch_preset(presetId: string): Promise<ActionResult>
  reconnect_twitch(): Promise<ActionResult>
  get_credentials(): Promise<CredentialsResponse>
  get_ai_provider_settings(): Promise<AIProviderSettingsResponse>
  get_ai_setup(): Promise<AISetupResponse>
  save_ai_setup(settings: AISetupSettings): Promise<ActionResult>
  save_ai_shared_instructions(text: string | null): Promise<AISetupResponse>
  get_auto_replies(): Promise<AutoReplyResponse>
  save_auto_replies(settings: AutoReplySettings, expectedCommandSet: string): Promise<AutoReplyResponse>
  get_reply_interval(): Promise<ActionResult & { command_set: string; seconds?: number }>
  set_reply_interval(seconds: number, expectedCommandSet: string): Promise<ActionResult & { seconds?: number }>
  get_command_sets(): Promise<CommandSetsResponse>
  select_command_set(key: string): Promise<CommandSetsResponse>
  copy_command_set(target: string, confirmed: boolean, source?: string): Promise<CommandSetsResponse>
  get_cooldown_priority(): Promise<ActionResult & { command_set: string; roles?: CooldownPriority; viewers?: string[] }>
  set_cooldown_priority(roles: CooldownPriority, expectedCommandSet: string): Promise<ActionResult & { roles?: CooldownPriority }>
  set_priority_viewers(viewers: string[], expectedViewers: string[], expectedCommandSet: string): Promise<ActionResult & { viewers?: string[] }>
  save_ai_connection(connection: AIConnectionInput): Promise<ActionResult & { id?: AIProviderId; key_removed?: boolean }>
  remove_ai_connection(connectionId: AIProviderId): Promise<ActionResult>
  get_setup_guide(): Promise<ActionResult & { dismissed?: boolean; ai_skipped?: boolean }>
  save_setup_guide(dismissed: boolean, ai_skipped: boolean): Promise<ActionResult & { dismissed?: boolean; ai_skipped?: boolean }>
  get_ai_language_settings(): Promise<AILanguageSettingsResponse>
  update_ai_language_settings(mode: string, allowedLanguages: string[], fallbackLanguage: string): Promise<ActionResult>
  discover_ai_models(provider?: AIProviderId): Promise<ModelDiscoveryResponse>
  replace_credential(name: CredentialName, value: string): Promise<ActionResult>
  remove_credential(name: CredentialName): Promise<ActionResult>
  test_credential(name: CredentialName): Promise<ActionResult>
  update_server_twitch_settings(clientId: string, botUsername: string, botUserId: string, channel: string, channelUserId: string): Promise<ActionResult>
  switch_server_twitch_preset(presetId: string): Promise<ActionResult>
  begin_twitch_authorization(): Promise<TwitchAuthorizationBeginResponse>
  complete_twitch_authorization(callbackUrl: string): Promise<ActionResult>
  cancel_twitch_authorization(): Promise<ActionResult>
  start_bot(): Promise<ActionResult>
  stop_bot(): Promise<ActionResult>
  open_external_link(destination: 'repository' | 'license' | 'third_party_notices' | 'author_twitch' | 'twitch_developer_console' | 'twitch_authorization' | 'releases'): Promise<ActionResult>
}

export interface ActionResult {
  ok: boolean
  changed?: boolean
  requires_reconnect?: boolean
  requires_restart?: boolean
  error?: string
  /** Stable code of a known backend message; the UI shows it in the selected language. */
  error_code?: string
  error_params?: Record<string, string>
}

export interface TwitchUserLookupResult extends ActionResult {
  /** Lowercase login -> numeric user ID; unknown logins are left out. */
  user_ids?: Record<string, string>
}

export interface TwitchPresetActionResult extends ActionResult {
  preset_id?: string
}

export interface TwitchAuthorizationBeginResponse extends ActionResult {
  url?: string
  expires_in?: number
}

declare global {
  interface Window {
    pywebview?: {
      api: { call: OperationTransport }
    }
  }
}

let pendingBridge: Promise<PythonApi> | null = null
let desktopClient: { call: OperationTransport; api: PythonApi } | null = null

function readyBridge(): PythonApi | null {
  const api = window.pywebview?.api
  if (!api || typeof api.call !== 'function') return null
  if (!desktopClient || desktopClient.call !== api.call) {
    desktopClient = { call: api.call, api: createOperationClient((name, args = {}) => api.call(name, args)) }
  }
  return desktopClient.api
}

export async function waitForBridge(): Promise<PythonApi> {
  if (isBrowserMode()) return localizedApi(browserClient)
  const ready = readyBridge()
  if (ready) {
    registerDesktopLanguageBridge(ready)
    return localizedApi(ready)
  }
  if (pendingBridge) {
    return pendingBridge
  }

  pendingBridge = new Promise((resolve, reject) => {
    const onReady = () => {
      const api = readyBridge()
      if (!api) {
        return
      }
      window.clearTimeout(timeout)
      window.removeEventListener('pywebviewready', onReady)
      resolve(api)
    }
    const timeout = window.setTimeout(
      () => {
        window.removeEventListener('pywebviewready', onReady)
        reject(new Error(catalogFor(shell).transport.bridgeUnavailable))
      },
      8000,
    )
    window.addEventListener('pywebviewready', onReady)
    // Close the gap between the initial readiness check and listener registration.
    onReady()
  })
  try {
    const api = await pendingBridge
    registerDesktopLanguageBridge(api)
    return localizedApi(api)
  } catch (error) {
    pendingBridge = null
    throw error
  }
}

// The server marks its own document. A delayed desktop bridge must never select HTTP.
export function isBrowserMode(): boolean {
  return document.querySelector('meta[name="heetkit-transport"]')?.getAttribute('content') === 'http'
}

export interface ManagementSnapshot {
  status: AppStatus
  ai_status: AIStatus
}

export interface ManagementSetup extends ActionResult {
  twitch: TwitchConnectionSettings
  credentials: CredentialInfo[]
  aiProvider: AIProviderSettings
}

import { browserCall, call } from './httpTransport'
import { createOperationClient, type OperationTransport } from './operationClient'
import { localizeResult, localizedApi } from './i18n/errors'
import { registerDesktopLanguageBridge } from './i18n/language'

const browserClient = createOperationClient(browserCall)

export function setBrowserOperationMode(mode: BrowserOperationMode): Promise<ActionResult> {
  return call<ActionResult>('set_bot_mode', { mode }).then(localizeResult)
}

export function getBrowserSnapshot(): Promise<ManagementSnapshot> {
  return call<ManagementSnapshot>('get_snapshot')
}

export function getBrowserSetup(): Promise<ManagementSetup> {
  return call<ManagementSetup>('get_management_setup').then(localizeResult)
}
