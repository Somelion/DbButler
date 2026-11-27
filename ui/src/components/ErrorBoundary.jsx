import { Component } from "react";
import i18n from "../i18n";
import { Alert } from "./Feedback";
import CopyButton from "./CopyButton";
import styles from "./ErrorBoundary.module.css";

// Catches a rendering error in its subtree so one broken widget doesn't
// blank the whole app. Shows what failed, a "Try again" that re-renders the
// subtree, and the error text to copy into a bug report.
//
//   <ErrorBoundary resetKey={screenKey}>…</ErrorBoundary>
//
// `resetKey`: when it changes (e.g. the user navigates to another screen),
// a caught error is cleared automatically. `compact` renders a one-line
// variant for small cards.
export default class ErrorBoundary extends Component {
  constructor(props) {
    super(props);
    this.state = { error: null, resetKey: props.resetKey };
  }

  static getDerivedStateFromError(error) {
    return { error };
  }

  static getDerivedStateFromProps(props, state) {
    if (props.resetKey !== state.resetKey) return { error: null, resetKey: props.resetKey };
    return null;
  }

  componentDidCatch(error, info) {
    // Keep the stack in the console for whoever opens DevTools.
    console.error("DbButler: a part of the screen failed to render", error, info?.componentStack);
  }

  render() {
    const { error } = this.state;
    if (!error) return this.props.children;

    const t = (key) => i18n.t(`common:errorBoundary.${key}`);
    const details = `${error.name ?? "Error"}: ${error.message ?? String(error)}\n${location.pathname}\n${error.stack ?? ""}`;

    return (
      <Alert tone="critical" title={t("title")} compact={this.props.compact}>
        {!this.props.compact && <p>{t("body")}</p>}
        <div className={styles.actions}>
          <button type="button" className="button-secondary button-sm" onClick={() => this.setState({ error: null })}>
            {t("retry")}
          </button>
          <CopyButton text={details} label={t("copy")} />
        </div>
      </Alert>
    );
  }
}
