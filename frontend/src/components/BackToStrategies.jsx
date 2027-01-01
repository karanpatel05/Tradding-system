import { ChevronLeft } from "./strategyUi.jsx";

// The one way back to the list, on every page that is opened from it.
export default function BackToStrategies({ onBack }) {
  return (
    <button type="button" className="strat-back" onClick={onBack}>
      <ChevronLeft />
      Strategies
    </button>
  );
}
