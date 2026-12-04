import DefaultTheme from "vitepress/theme";
import Layout from "./Layout.vue";
import StudioHome from "./StudioHome.vue";
import "@fontsource/barlow-condensed/latin-600.css";
import "@fontsource/ibm-plex-mono/latin-400.css";
import "./studio.css";

export default {
  extends: DefaultTheme,
  Layout,
  enhanceApp({ app }) {
    app.component("StudioHome", StudioHome);
  },
};
