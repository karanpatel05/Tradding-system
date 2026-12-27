// The dashboard itself: its code and styles, in one place so LoadOperator can fetch both only
// after the session check. The order matters: operator.css overrides the components' own.
import "./styles.css";
import App from "./App.jsx";
import "./operator.css";

export default App;
