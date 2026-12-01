declare module 'claude-code' {
  interface PluginState {
    insideman: {
      superseded: Record<string, string>
      expanded: StateFamily<boolean>
    }
  }
}
