#!/usr/bin/env python3
"""
run_tests.py — Zero-dependency universal test runner.
------------------------------------------------------
Runs the full system test suite in any environment, including bare
inspection environments without third-party packages installed.
"""

import os
import sys
import unittest

# Ensure current directory and project directory are on sys.path
PROJECT_DIR = os.path.dirname(os.path.abspath(__file__))
if PROJECT_DIR not in sys.path:
    sys.path.insert(0, PROJECT_DIR)

# Auto-fallback to standalone_flask_shim if flask is missing
try:
    import flask
except ImportError:
    import standalone_flask_shim
    sys.modules["flask"] = standalone_flask_shim

import test_system

def main():
    loader = unittest.TestLoader()
    suite = loader.loadTestsFromModule(test_system)
    runner = unittest.TextTestRunner(verbosity=2)
    print("=" * 70)
    print(f"Running GroceryPro automated test suite ({suite.countTestCases()} test methods)...")
    print(f"Python interpreter: {sys.executable} ({sys.version.split()[0]})")
    print(f"Flask available: {'Yes' if 'flask' in sys.modules and getattr(sys.modules['flask'], '__file__', None) and 'standalone' not in str(sys.modules['flask']) else 'No (using zero-dependency shim)'}")
    print("=" * 70)
    result = runner.run(suite)
    sys.exit(0 if result.wasSuccessful() else 1)

if __name__ == "__main__":
    main()
