// ESLint flat config for dashboard JS.
// Run: npx eslint static/dashboard.js
// Targets the exact bug classes we've hit: TDZ, write-only vars, self-references.

export default [
  {
    files: ['static/dashboard.js'],
    languageOptions: {
      ecmaVersion: 2022,
      sourceType: 'script',
      globals: {
        window: 'readonly',
        document: 'readonly',
        navigator: 'readonly',
        location: 'readonly',
        history: 'readonly',
        fetch: 'readonly',
        requestAnimationFrame: 'readonly',
        cancelAnimationFrame: 'readonly',
        setTimeout: 'readonly',
        clearTimeout: 'readonly',
        setInterval: 'readonly',
        clearInterval: 'readonly',
        addEventListener: 'readonly',
        innerWidth: 'readonly',
        innerHeight: 'readonly',
        devicePixelRatio: 'readonly',
        console: 'readonly',
        Image: 'readonly',
        ResizeObserver: 'readonly',
        AbortController: 'readonly',
        IntersectionObserver: 'readonly',
        Intl: 'readonly',
        URLSearchParams: 'readonly',
        Set: 'readonly',
        Map: 'readonly',
        Float64Array: 'readonly',
        Math: 'readonly',
        Date: 'readonly',
        Promise: 'readonly',
        JSON: 'readonly',
        Object: 'readonly',
        Array: 'readonly',
        String: 'readonly',
        isNaN: 'readonly',
        parseInt: 'readonly',
        encodeURIComponent: 'readonly',
        Infinity: 'readonly',
      },
    },
    rules: {
      // Catches TDZ: using const/let before declaration
      'no-use-before-define': ['error', { variables: true, functions: false, classes: true }],
      // Catches write-only variables (assigned but never read)
      'no-unused-vars': ['warn', { vars: 'all', args: 'after-used', caughtErrors: 'none' }],
      // Catches self-assignment (x = x)
      'no-self-assign': 'error',
      // Catches variable shadowing in nested scopes
      'no-shadow': ['warn', { builtinGlobals: false }],
      // Catches undefined variables (typos, missing refs)
      'no-undef': 'error',
      // Catches stray expressions with no side effect
      'no-unused-expressions': 'error',
      // Catches impossible conditions
      'no-constant-condition': 'warn',
    },
  },
];
