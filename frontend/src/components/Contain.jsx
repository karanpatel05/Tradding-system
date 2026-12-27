// Keeps a display error in the part of the screen where it happened. Without this, React
// takes the whole page down. It catches errors while drawing; a failed request or click is
// handled where it happens. Nothing of the dashboard is imported here, because the login
// page uses it too. What to show instead, and Emergency stop, are in ErrorBoundary.jsx.
import { Component } from "react";

export default class Contain extends Component {
  state = { error: null };

  static getDerivedStateFromError(error) {
    // Even `throw null` counts as an error.
    return { error: error ?? new Error("Unknown error") };
  }

  componentDidCatch(error, info) {
    console.error(`${this.props.name || "Part of the page"} stopped working`, error, info?.componentStack);
  }

  retry = () => this.setState({ error: null });

  render() {
    const { error } = this.state;
    // No fallback: the part is left out.
    return error ? this.props.fallback?.({ error, retry: this.retry }) ?? null : this.props.children;
  }
}
