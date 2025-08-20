#!/usr/bin/env python3
"""
Test runner script for the trading application.

Usage:
    python run_tests.py              # Run all tests
    python run_tests.py unit         # Run only unit tests
    python run_tests.py integration  # Run only integration tests
"""

import sys
import subprocess
import argparse


def run_command(command, description):
    """Run a command and display results."""
    print(f"\n{description}")
    print("=" * len(description))
    
    result = subprocess.run(command, shell=True, capture_output=True, text=True)
    
    if result.returncode == 0:
        print("✅ PASSED")
        if result.stdout:
            print(result.stdout)
    else:
        print("❌ FAILED")
        if result.stderr:
            print("STDERR:", result.stderr)
        if result.stdout:
            print("STDOUT:", result.stdout)
    
    return result.returncode == 0


def main():
    parser = argparse.ArgumentParser(description='Run tests for the trading application')
    parser.add_argument('test_type', nargs='?', choices=['unit', 'integration', 'connection', 'all'], 
                       default='all', help='Type of tests to run (default: all)')
    parser.add_argument('-v', '--verbose', action='store_true', 
                       help='Verbose output')
    
    args = parser.parse_args()
    
    verbose_flag = '-v' if args.verbose else ''
    success = True
    
    if args.test_type in ['unit', 'all']:
        success &= run_command(
            f'python -m unittest tests.test_trailing_stop_trader {verbose_flag}',
            'Running Unit Tests'
        )
    
    if args.test_type in ['integration', 'all']:
        success &= run_command(
            f'python -m unittest tests.test_integration {verbose_flag}',
            'Running Integration Tests'
        )
    
    if args.test_type in ['connection', 'all']:
        success &= run_command(
            f'python -m unittest tests.test_connection_tester {verbose_flag}',
            'Running Connection Tester Tests'
        )
    
    if args.test_type == 'all':
        print(f"\n{'='*50}")
        run_command(
            f'python -m unittest discover tests {verbose_flag}',
            'Running All Tests Together'
        )
    
    print(f"\n{'='*50}")
    if success:
        print("🎉 All tests completed successfully!")
        return 0
    else:
        print("💥 Some tests failed!")
        return 1


if __name__ == '__main__':
    sys.exit(main())
