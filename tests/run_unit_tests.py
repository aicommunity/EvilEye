#!/usr/bin/env python3
"""
Скрипт для запуска unit тестов.
"""

import argparse
import sys

if __package__:
    from .run_all_tests import run_tests
else:
    from run_all_tests import run_tests

def run_unit_tests(category=None, verbose=False, parallel=False):
    return run_tests('unit', category, verbose, parallel=parallel)


def main():
    """Главная функция."""
    parser = argparse.ArgumentParser(description='Run unit tests')
    parser.add_argument('--category', 
                       help='Run tests for specific category (capture, detection, etc.)')
    parser.add_argument('-v', '--verbose', action='store_true',
                       help='Verbose output')
    parser.add_argument('-p', '--parallel', action='store_true',
                       help='Run tests in parallel (requires pytest-xdist)')
    
    args = parser.parse_args()
    
    exit_code = run_unit_tests(
        category=args.category,
        verbose=args.verbose,
        parallel=args.parallel
    )
    
    sys.exit(exit_code)

if __name__ == '__main__':
    main()

