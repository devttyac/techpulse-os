/** @type {import('tailwindcss').Config} */
module.exports = {
  darkMode: 'class',
  content: [
    '../static/index.html',
    '../static/js/**/*.js',
  ],
  theme: {
    extend: {
      fontFamily: {
        sans: [
          'Manrope',
          'ui-sans-serif',
          'system-ui',
          '-apple-system',
          'BlinkMacSystemFont',
          '"Segoe UI"',
          '"Helvetica Neue"',
          'Arial',
          'sans-serif',
        ],
        serif: [
          'Newsreader',
          'Georgia',
          'ui-serif',
          'serif',
        ],
        display: [
          'Sora',
          'Manrope',
          'system-ui',
          'sans-serif',
        ],
        mono: [
          '"Google Sans Code"',
          'ui-monospace',
          'SFMono-Regular',
          'Menlo',
          'Monaco',
          'Consolas',
          '"Liberation Mono"',
          '"Courier New"',
          'monospace',
        ],
      },
      screens: {
        xs: '400px',
      },
      colors: {
        gray: {
          400: 'var(--fg-dim)',
        },
      },
      borderColor: {
        DEFAULT: 'var(--border-subtle)',
      },
    },
  },
  safelist: [
    'hidden',
    'flipped',
    'is-flipped',
    'animate-spin',
  ],
  plugins: [],
};
