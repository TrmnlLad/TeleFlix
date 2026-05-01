import type { Config } from "tailwindcss";
import defaultTheme from "tailwindcss/defaultTheme";
import forms from "@tailwindcss/forms";
import typography from "@tailwindcss/typography";
import aspectRatio from "@tailwindcss/aspect-ratio";

// Theme tokens ported from Seerr's tailwind.config.js (MIT) — see NOTICES.md.
export default {
  content: ["./index.html", "./src/**/*.{ts,tsx}"],
  theme: {
    extend: {
      transitionProperty: {
        "max-height": "max-height",
        width: "width",
      },
      colors: {
        bg: {
          DEFAULT: "#080b14",
          1: "#0f1424",
          2: "#1a2138",
          3: "#252e4a",
        },
        accent: {
          DEFAULT: "#e50914",
          hover: "#f40612",
          muted: "#b80710",
        },
        text: {
          1: "#ffffff",
          2: "#d1d5db",
          3: "#9ca3af",
          4: "#6b7280",
        },
      },
      fontFamily: {
        sans: ["Inter", ...defaultTheme.fontFamily.sans],
        display: ["'Bebas Neue'", "Anton", "Inter", ...defaultTheme.fontFamily.sans],
      },
      boxShadow: {
        "card-hover": "0 12px 24px -8px rgba(0,0,0,0.7)",
      },
      typography: ({ theme }) => ({
        DEFAULT: {
          css: {
            color: theme("colors.gray.300"),
            a: {
              color: theme("colors.indigo.500"),
              "&:hover": { color: theme("colors.indigo.400") },
            },
            h1: { color: theme("colors.gray.300") },
            h2: { color: theme("colors.gray.300") },
            h3: { color: theme("colors.gray.300") },
            h4: { color: theme("colors.gray.300") },
            h5: { color: theme("colors.gray.300") },
            h6: { color: theme("colors.gray.300") },
            strong: { color: theme("colors.gray.400") },
            code: { color: theme("colors.gray.300") },
            figcaption: { color: theme("colors.gray.500") },
          },
        },
      }),
    },
    aspectRatio: {
      auto: "auto",
      square: "1 / 1",
      video: "16 / 9",
      ...Object.fromEntries(Array.from({ length: 16 }, (_, i) => [String(i + 1), `${i + 1}`])),
    },
  },
  plugins: [forms, typography, aspectRatio],
} satisfies Config;
